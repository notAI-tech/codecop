"""The data an observed statement is benchmarked on, without an agent: table definitions and a data profile from the
pulled catalog alone.

The agent's profile (profile.py) says how values are distributed. For a statement production ran (observed.py) no agent
was asked, so this profile is mechanical and says so on every column (`source: catalog, no agent`, low confidence):
  - rows, column sizes and the sizes by age come from the real catalog (profile.apply_facts), as for any profile;
  - the generator kind of a column the statement uses comes from its type: a time column spans the table's partitions,
    a string in the sorting key or named as an identifier is a key, a string the code compares with literals takes
    those literals, a number is a range; a column the statement does not use is left to its default, except text that
    is part of the row's width (added by apply_facts at its real size);
  - each candidate gets a fixture of its own: its parameter values and the code's literals on a share of the rows
    worked out from production's median run (rows read per run over the table's rows). fidelity.py then corrects shares,
    gives the heavy run values of its own and makes an empty typical run empty, as for every candidate.
A table the agent's profile already describes keeps the agent's columns; the candidate only adds its fixture there.
Each candidate records which description each of its tables has (`observed.profile_basis`: agent profile / catalog
only); `codecop profile --observed` (paid) has the agent describe the catalog-only ones.

What the catalog-only description takes from the real catalog and the statement besides types: the partition key's time
column follows the real rows per partition (time_shares); a number column the statement reads as a time is a time
(observed.epoch_units); the time columns one window bounds hold one moment (link_times); two tables the statement joins
keep the join (link_joins, relations.py); the fixture states production's median rows read and the run's window
(fixture_for), which bench.target_shares turns into a share of the sandbox table at each scale.
"""

from __future__ import annotations

import copy
import re

from . import profile as profile_mod
from .observed import TIME_TYPE, base_type

KEY_NAME = re.compile(r"(?:^|_)(id|uuid|key|hash|email|tenant|subscriber|user|account|org|device|session|request)(?:_|$)", re.I)
GROUP_NAME = re.compile(r"^(?:\w+_)?(tenant|org|organization|account|workspace|customer|company)(?:_id|_uuid)?$", re.I)
GROUP_DISTINCT = 50
KIND_NAME = re.compile(r"(?:^|_)(type|kind|category|status|state|level|provider|channel|mode|action|outcome|origin|surface|source)$", re.I)
SOURCE = "catalog, no agent: the generator kind follows the column's type; distinct counts are guesses (no sample was read)"
AGENT, CATALOG = "agent profile", "catalog only"       # where a table's data description comes from, per observed candidate
MIN_SHARE, MAX_SHARE = 1e-5, 0.5


def _literal_equalities(sql: str, columns: set[str], filters_only: bool = False) -> dict[str, list[str]]:
    """column -> the string literals the statement compares it with (`kind = 'admin'`, `kind IN ('a', 'b')`).
    `filters_only`: only comparisons in WHERE, PREWHERE, ON and HAVING (the ones that decide which rows are read)."""
    from .observed import FILTER_CLAUSES, _clause, tokens
    toks = tokens(sql)
    out: dict[str, list[str]] = {}
    for i, t in enumerate(toks):
        if t["kind"] != "str" or i < 2:
            continue
        if filters_only and _clause(toks, i) not in FILTER_CLAUSES:
            continue
        j = i - 1
        while j > 0 and (toks[j]["text"] in (",", "(") or toks[j]["kind"] == "str"):     # inside an IN list
            j -= 1
        op = toks[j]["text"].lower() if toks[j]["text"] in ("=", "==") or toks[j]["key"] == "in" else ""
        if not op or j < 1 or toks[j - 1]["kind"] != "ident":
            continue
        col = toks[j - 1]["key"].rsplit(".", 1)[-1]
        if col in columns:
            out.setdefault(col, []).append(t["text"][1:-1].replace("\\'", "'"))
    return {k: list(dict.fromkeys(v)) for k, v in out.items() if v}


def column_spec(col: dict, rows: int, *, sorting: list[str], days_back: float, literals: list[str] | None, unique: bool = False,
                epoch: str | None = None, by_age: dict | None = None) -> dict:
    """A generator description of one real column, from its type, its place in the sorting key and the literals the code
    compares it with. `unique`: the last column of a deduplicating table's key, which makes each generated row its own
    (a ReplacingMergeTree keeps one row per key). `epoch`: a number column the statement reads as a time in this unit
    (observed.epoch_units): generated as times, not as 0..1000. `by_age`: the real rows per period of the partition key's
    time column (time_shares): times follow them instead of an even spread."""
    name, t = col["name"], col.get("type", "")
    b = base_type(t)
    while b.startswith("Array("):         # an array is generated as one element of its element type (datagen.into_type)
        b = base_type(b[6:-1])
    spec: dict = {"name": name, "source": SOURCE, "confidence": "low", "evidence": "inferred"}
    if unique and b.startswith(("String", "FixedString")) and not literals:
        spec.update(kind="unique")
    elif literals and b.startswith("Enum") and re.search(r"'\s*=", b):
        # an Enum takes only its labels (any other value fails the whole load): the code's literals that are labels, and
        # the type's other labels as the rest
        labels = re.findall(r"'((?:[^'\\]|\\.)*)'\s*=", b)
        keep = [v for v in literals if v in labels] or labels[:1]
        rest = [v for v in labels if v not in keep]
        spec.update(kind="categorical", values=[{"value": v, "weight": 1} for v in keep + rest[:1]])
    elif b.startswith("Enum") and re.search(r"'\s*=", b):
        # an Enum the code compares with nothing: its labels (text cast to it fails the whole load)
        spec.update(kind="categorical", values=[{"value": v, "weight": 1} for v in re.findall(r"'((?:[^'\\]|\\.)*)'\s*=", b)])
    elif literals and not (GROUP_NAME.search(name) or (KEY_NAME.search(name) and not KIND_NAME.search(name))):
        spec.update(kind="categorical", values=[{"value": v, "weight": 1} for v in literals] + [{"value": f"{name}-other", "weight": 1}])
    # a key-like column (tenant, project, user id) the code compares with a literal keeps many values: as the literal and
    # one other value, an equality on it selected half the table. The literal reaches rows through the fixture.
    elif TIME_TYPE.match(b) or (epoch and re.match(r"U?Int\d+", b)):
        spec.update(kind="timestamp", days_back=round(max(days_back, 1.0), 1), distribution="uniform", **({"epoch": epoch} if epoch else {}))
        if by_age:
            spec.update(by_age=by_age, source=SOURCE + "; the times follow the real rows per partition (catalog)")
        if epoch:
            spec["source"] = spec["source"] + f"; a number the statement reads as {epoch} since the epoch"
    elif b in ("Bool",) or b == "UInt8":
        spec.update(kind="int", min=0, max=1)
    elif re.match(r"U?Int\d+", b):
        spec.update(kind="int", min=0, max=1000)
    elif re.match(r"Float|Decimal", b):
        spec.update(kind="float", min=0, max=1000)
    elif b.startswith(("String", "FixedString", "UUID")) and GROUP_NAME.search(name):
        # a tenant, an organization, an account: a few dozen, a few hold most rows (a guess, said; the statement's own
        # tenant gets its rows from the fixture). As one id per ten rows every tenant had ten rows
        spec.update(kind="key", distinct=GROUP_DISTINCT, distribution="skewed",
                    source=SOURCE + f"; a tenant-like name: {GROUP_DISTINCT} values, skewed (a guess)")
    elif b.startswith(("String", "FixedString", "UUID")) and KIND_NAME.search(name) and not KEY_NAME.search(name):
        spec.update(kind="key", distinct=20, distribution="skewed", source=SOURCE + "; a type-like name: 20 values, skewed (a guess)")
    elif b.startswith(("String", "FixedString", "UUID")) and (name in sorting or KEY_NAME.search(name)):
        first = sorting[:1] == [name]
        spec.update(kind="key", distinct=max(min(rows // (20_000 if first else 10), 1_000_000), 20 if first else 100), distribution="skewed" if first else "uniform")
    elif "LowCardinality" in t:
        spec.update(kind="key", distinct=20, distribution="skewed")
    else:
        spec.update(kind="text", avg_len=32)
    return spec


MAX_AGE_PERIODS = 120        # periods a time column's spread keeps one by one, newest first; the rest are spread evenly as one


def time_shares(facts, engine: str, name: str) -> tuple[str | None, dict | None]:
    """(time column of the partition key, {unit, shares}) from the real rows per partition: `shares[k]` is the share of
    the table's rows in the period k periods before the newest partition. (None, None) when the partitions are not
    periods of time or the pull has no rows per partition."""
    from . import sizes
    when = facts.partition_time(engine, name) if facts and hasattr(facts, "partition_time") else None
    t = (facts.tables(engine).get(name) or {}) if facts else {}
    d = t.get("partition_parts") or {}
    if not when or not when.get("column") or not d.get("ids") or not d.get("rows"):
        return None, None
    by_back: dict[int, int] = {}
    for pid, rows in zip(d["ids"], d["rows"]):
        day = sizes.partition_day(pid)
        if day:
            back = sizes.periods_back(when["unit"], when["newest"], day)
            by_back[back] = by_back.get(back, 0) + int(rows or 0)
    total = sum(by_back.values())
    if not total:
        return None, None
    last = max(by_back)
    shares = [by_back.get(k, 0) / total for k in range(min(last + 1, MAX_AGE_PERIODS))]
    if last + 1 > MAX_AGE_PERIODS:
        shares[-1] += sum(v for k, v in by_back.items() if k >= MAX_AGE_PERIODS) / total
    return when["column"], {"unit": when["unit"], "shares": [round(s, 6) for s in shares], "basis": "real rows per partition"}


def _days_back(t: dict) -> float:
    """How many days a time column of the table spans: from its partition ids when they are dates, else 30."""
    from . import sizes
    ids = list((t.get("partition_parts") or {}).get("ids") or [])
    days = [d for d in (sizes.partition_day(p) for p in ids) if d]
    if len(days) >= 2:
        return max((max(days) - min(days)).days + 1, 1)
    return 30.0


DEDUPLICATING = re.compile(r"(Replacing|Collapsing|VersionedCollapsing|Coalescing|Aggregating|Summing)MergeTree", re.I)


WHOLE_ROW = re.compile(r"(?:\bselect\s+(?:distinct\s+)?|,\s*|\.)\*|\b(?:to_jsonb?|row_to_json|jsonb?_populate_record|hstore)\s*\(\s*\"?[A-Za-z_]\w*\"?\s*\)",
                       re.I)


def whole_row(sql: str) -> bool:
    """The statement reads whole rows of a table: `SELECT *`, `alias.*`, or a row turned into JSON (`to_jsonb(alias)`)."""
    text = re.sub(r"'(?:[^'\\]|\\.|'')*'", "''", sql or "")
    return bool(WHOLE_ROW.search(text))


def _used_columns(sql: str, columns: list[dict], sorting: list[str]) -> list[dict]:
    """The columns a statement names, the sorting key's columns (they decide which rows a deduplicating table keeps), and
    every column of a Nested structure one of them belongs to (its arrays must have one length)."""
    words = {w.lower() for w in re.findall(r"[A-Za-z_][\w.]*", sql or "")} | {w.lower().split(".")[-1] for w in re.findall(r"[A-Za-z_][\w.]*", sql or "")}
    if whole_row(sql):
        # `SELECT *`, `t.*`, `to_jsonb(t)`, `row_to_json(t)`: every column is read, though none is named
        return list(columns)
    used = {c["name"] for c in columns if c["name"].lower() in words or c["name"] in sorting}
    if not used and columns:
        # a statement that names none of the table's columns (`count(*)`) still reads its rows: the first column holds them
        return [columns[0]]
    nested = {n.split(".", 1)[0] for n in used if "." in n} | {c["name"].split(".", 1)[0] for c in columns
                                                                 if "." in c["name"] and c["name"].split(".", 1)[0].lower() in words}
    used |= {c["name"] for c in columns if "." in c["name"] and c["name"].split(".", 1)[0] in nested}
    return [c for c in columns if c["name"] in used]


NUMERIC_TYPE = re.compile(r"^(U?Int\d+|Float\d+|Decimal\w*(\(.*\))?|Bool)$")
NUMBER = re.compile(r"^\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*$")


def value_fits(value, ch_type: str) -> bool:
    """Whether a value can be written into a column of this type as it is: a number for a numeric column (a list of
    numbers for an Array of them), anything for the rest. A value that does not fit is the value of an expression around
    the column, not of the column."""
    bt = base_type(ch_type or "")
    while bt.startswith(("Array(", "LowCardinality(")):
        bt = base_type(bt[bt.index("(") + 1:-1])
    if not NUMERIC_TYPE.match(bt):
        return True
    items = value if isinstance(value, list) else [value]
    return all(isinstance(x, (int, float)) or (isinstance(x, str) and (bool(NUMBER.match(x)) or (bt == "Bool" and x.lower() in ("true", "false"))))
               for x in items if x is not None)


def fixture_for(cand: dict, real_rows: int, real_columns: list[dict]) -> dict | None:
    """The candidate's own rows in one table: its parameter values and the code's literals, on a share of the rows from
    production's median run. None when the candidate pins no value of this table."""
    values = []
    pinned = {}
    columns = {c["name"] for c in real_columns}
    types = {c["name"]: c.get("type", "") for c in real_columns}
    # the code's literals in the filters first, then the parameters of the filters: a value compared in the SELECT list
    # (`if(kind = ?, ...)`) decides nothing about which rows are read, and a time column gets its range, not a value
    for col, lits in _literal_equalities(cand.get("baseline_sql") or "", columns, filters_only=True).items():
        if not TIME_TYPE.match(base_type(types.get(col, ""))) and value_fits(lits[0], types.get(col, "")):
            pinned.setdefault(col, lits[0])
    for name, p in ((cand.get("observed") or {}).get("params") or {}).items():
        col = p.get("column")
        # a parameter with a time form is compared with an expression of the column (`toDate(fromUnixTimestamp64Milli(
        # event_time)) IN ({p:String})` on a UInt64 of epoch ms): its value is a day, not a value the column holds, and
        # written into the column it was "Cannot parse string '2026-11-29' as UInt64"
        if (col in columns and p.get("op") in ("=", "==", "in") and name in (cand.get("params") or {}) and not p.get("time")
                and p.get("clause") in ("where", "prewhere", "on", "having") and not TIME_TYPE.match(base_type(types.get(col, "")))
                and value_fits(cand["params"][name], types.get(col, ""))):
            pinned.setdefault(col, cand["params"][name])
    for col, value in pinned.items():
        values.append({"column": col, "value": value})
    if not values:
        return None
    o = cand.get("observed") or {}
    spread = (o.get("production") or {}).get("spread") or {}
    rows_read = (spread.get("rows_read") or [None])[0] if spread else None
    rows_read = rows_read if rows_read is not None else o.get("rows_read_per_run")
    share = min(max(float(rows_read or 0) / real_rows, MIN_SHARE), MAX_SHARE) if real_rows else 0.01
    returned = (spread.get("rows_returned") or [None])[0] if spread else o.get("rows_returned_per_run")
    # the time columns of this table the run's window bounds: the share must hold the rows read inside that window
    hours = float(o.get("time_window_hours") or 24)
    window = sorted({p["column"] for p in (o.get("params") or {}).values() if p.get("time") and p.get("column") in columns
                     and p["time"].get("at") in ("start", "end")})
    return {"id": cand["finding"], "values": values, "share": round(share, 6), "min_rows": max(min(int(returned or 1), 10_000), 1),
            # bench.target_shares turns these into the share of the sandbox table at each scale: rows that read like the
            # median run, inside the run's time window (the real table's share would be a few rows of a scaled table)
            "target_rows": int(rows_read or 0), **({"window": {"columns": window, "hours": hours}} if window else {}),
            "basis": "catalog, no agent: production's median rows read per run, inside the run's time window, as rows of the sandbox table"}


def joins_of(sql: str, tables: list[str]) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """The joins between two of `tables` a statement makes: [(left table, right table, [(left column, right column)])].

    `... FROM a ... JOIN (SELECT ... FROM b ...) AS x USING (k1, k2)` and `JOIN b ON a.k = b.k AND ...`. The left table is
    the last of `tables` named before the JOIN, the right one the first named after it."""
    from .observed import tokens
    toks = tokens(sql or "")
    names = {t.lower() for t in tables}
    out = []
    for i, t in enumerate(toks):
        if t["key"] != "join":
            continue
        left = next((x["key"].rsplit(".", 1)[-1] for x in reversed(toks[:i]) if x["kind"] == "ident" and x["key"].rsplit(".", 1)[-1] in names), None)
        right_at = next((j for j in range(i + 1, len(toks)) if toks[j]["kind"] == "ident" and toks[j]["key"].rsplit(".", 1)[-1] in names), None)
        if left is None or right_at is None:
            continue
        right = toks[right_at]["key"].rsplit(".", 1)[-1]
        if left == right:
            continue
        # the join's own condition: the first USING ( ... ) or ON ... at the JOIN's depth after its right side
        depth, k = 0, i + 1
        pairs: list[tuple[str, str]] = []
        while k < len(toks):
            x = toks[k]
            depth += x["text"] == "("
            depth -= x["text"] == ")"
            if depth < 0:
                break
            if depth == 0 and x["key"] == "using" and k + 1 < len(toks) and toks[k + 1]["text"] == "(":
                m = k + 2
                while m < len(toks) and toks[m]["text"] != ")":
                    if toks[m]["kind"] == "ident":
                        pairs.append((toks[m]["key"], toks[m]["key"]))
                    m += 1
                break
            if depth == 0 and x["key"] == "on":
                m = k + 1

                def operand(at: int) -> tuple[str | None, int]:
                    """A column, qualified or not (`u.user_id`), at token `at`: (its name, the index after it)."""
                    if at >= len(toks) or toks[at]["kind"] != "ident":
                        return None, at
                    while at + 2 < len(toks) and toks[at + 1]["text"] == "." and toks[at + 2]["kind"] == "ident":
                        at += 2
                    return toks[at]["key"], at + 1

                while m < len(toks) and toks[m]["key"] not in ("join", "where", "group", "order", "limit", "settings", "union"):
                    a, after = operand(m)
                    if a and after + 1 < len(toks) and toks[after]["text"] in ("=", "=="):
                        b, end = operand(after + 1)
                        if b:
                            pairs.append((a, b))
                            m = end
                            continue
                    m = max(after, m + 1)
                break
            if depth == 0 and x["key"] in ("join", "where", "group", "order", "limit", "union", "settings"):
                break
            k += 1
        if pairs:
            out.append((left, right, pairs))
    return out


def join_key_value(cand: dict, column: str, ch_type: str):
    """One value of a join key both sides of a candidate's own rows hold, of the key's type: `user_id-q-001`, a number,
    or a UUID derived from the finding. None for a type it can not be written as (a time, a container)."""
    import uuid as uuid_mod
    import zlib
    bt = base_type(ch_type or "")
    seed = f"{cand.get('finding', '')}:{column}"
    if bt == "UUID":
        # "qopt:": the seed from before the rename (formerly qopt), kept so the generated values stay the same
        return str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, f"qopt:{seed}"))
    if re.match(r"U?Int\d+$", bt):
        return 100 if bt.endswith("Int8") else 1_000_000 + zlib.crc32(seed.encode()) % 1_000_000
    if bt.startswith(("String", "FixedString")) or bt == "":
        return f"{column}-{str(cand.get('finding', '')).lower()}"
    return None


def pin_join_keys(by_table: dict, cand: dict, types: dict[str, dict[str, str]] | None = None) -> list[str]:
    """A candidate's own rows in two tables a relation joins meet on the join key: the parent's fixture rows and the
    child's get one key value of their own, unless the child's fixture already pins a column the relation carries.
    Without it the child's fixture rows (`enabled = 7`) pick parents by a hash of the row number, almost never the
    parent's fixture rows (`revoked = 7`), and the join of the candidate's rows returned nothing where production's
    returns rows ("the parameters match no rows")."""
    notes = []
    fid = cand.get("finding")
    tables = [t for t in cand.get("tables") or [] if t in by_table]
    for child_name in tables:
        child = by_table[child_name]
        cfx = next((f for f in child.get("fixtures") or [] if f.get("id") == fid), None)
        if cfx is None:
            continue
        for rel in child.get("relations") or []:
            pname = rel.get("parent_table")
            parent = by_table.get(pname)
            if parent is None or pname not in tables or pname == child_name:
                continue
            pfx = next((f for f in parent.get("fixtures") or [] if f.get("id") == fid), None)
            if pfx is None:
                continue
            carried = {rel["column"]} | {s["column"] for s in rel.get("same_as_parent") or []}
            if {v["column"] for v in cfx.get("values") or []} & carried:
                continue            # the child's rows already follow the parent's fixture rows through a shared value
            ptype = ((types or {}).get(pname) or {}).get(rel["parent_column"], "")
            ctype = ((types or {}).get(child_name) or {}).get(rel["column"], "")
            have = next((v["value"] for v in pfx.get("values") or [] if v["column"] == rel["parent_column"]), None)
            value = have if have is not None else join_key_value(cand, rel["parent_column"], ptype or ctype)
            if value is None or (ctype and ptype and base_type(ctype) != base_type(ptype) and not value_fits(value, ctype)):
                continue
            if have is None:
                pfx.setdefault("values", []).append({"column": rel["parent_column"], "value": value})
            cfx.setdefault("values", []).append({"column": rel["column"], "value": value})
            notes.append(f"{fid}: its rows in {child_name} and {pname} share the join key value of {rel['column']}")
    return notes


def link_joins(by_table: dict, cand: dict, agent_tables: set[str]) -> list[str]:
    """Rows of two catalog-only tables that a statement joins (`USING (account_id, user_id)`) are made to
    correspond: the right table's first join column follows the left table's rows (relations.py), its other join columns
    and the fixture's columns both tables have (tenant, region) come with the parent row. Generated one by one, the
    join of two such tables found no row, where production's finds the tenant's entities. Returns a note per relation."""
    notes = []
    fixture_cols = [v["column"] for t in by_table.values() for f in t.get("fixtures") or [] if f.get("id") == cand.get("finding")
                    for v in f.get("values") or []]
    for left, right, pairs in joins_of(cand.get("baseline_sql") or "", cand.get("tables") or []):
        if left in agent_tables or right in agent_tables or left not in by_table or right not in by_table:
            continue

        def own_key(table: str, cols: list[str]) -> bool:
            specs_ = {c["name"]: c for c in by_table[table].get("columns") or []}
            return any((specs_.get(c) or {}).get("kind") == "unique" for c in cols)
        if own_key(right, [b for _, b in pairs]) and not own_key(left, [a for a, _ in pairs]):
            # the right table holds one row per key (users by user_id): it is the parent, the left one follows it
            left, right, pairs = right, left, [(b, a) for a, b in pairs]
        child = by_table[right]
        left_cols = {c["name"] for c in by_table[left].get("columns") or []}
        specs = {c["name"]: c for c in child.get("columns") or []}
        pairs = [(a, b) for a, b in pairs if a in left_cols and b in specs]
        if not pairs:
            continue
        # the identifying column: the join column with the most distinct values (an id, not a type or a tenant)
        ident = max(pairs, key=lambda p: (specs[p[1]].get("kind") == "unique", int(specs[p[1]].get("distinct") or 0) if specs[p[1]].get("kind") == "key" else -1))
        if any(r.get("parent_table") == left or r.get("column") == ident[1] for r in child.get("relations") or []):
            continue
        shared = [(c, c) for c in dict.fromkeys(fixture_cols) if c in left_cols and c in specs and c != ident[1]]
        shared += [(a, b) for a, b in pairs if (a, b) != ident and (a, b) not in shared]
        child.setdefault("relations", []).append({
            "column": ident[1], "parent_table": left, "parent_column": ident[0],
            "same_as_parent": [{"column": b, "parent_column": a} for a, b in shared],
            "basis": f"catalog, no agent: the statement production ran ({cand.get('finding')}) joins {left} and {right} on "
                     + ", ".join(a if a == b else f"{a} = {b}" for a, b in pairs)})
        notes.append(f"{right}.{ident[1]} follows {left}'s rows (the statement production ran joins them)")
    return notes


def link_times(table: dict, cand: dict, name: str) -> None:
    """The time columns of this table that one candidate's window bounds together (`created_at` and `event_time`) hold
    the same moment: they get one spread and one draw (datagen `time_seed`). Drawn independently, a window of 24 h on
    two columns spread over 30 days meets one row in 900. The first of them with the real spread by partition leads."""
    o = cand.get("observed") or {}
    bounded = [p["column"] for p in (o.get("params") or {}).values() if p.get("time") and p["time"].get("at") in ("start", "end") and p.get("column")]
    specs = {c["name"]: c for c in table["columns"] if c.get("kind") == "timestamp"}
    together = list(dict.fromkeys(c for c in bounded if c in specs))
    if len(together) < 2:
        return
    lead = next((c for c in together if specs[c].get("by_age")), together[0])
    seed = specs[lead].get("time_seed") or f"{name}:{lead}"
    for c in together:
        s = specs[c]
        s.update(time_seed=seed, days_back=specs[lead].get("days_back"), distribution=specs[lead].get("distribution"))
        if specs[lead].get("by_age"):
            s["by_age"] = specs[lead]["by_age"]
        if c != lead and "one moment with" not in s.get("source", ""):
            s["source"] = s.get("source", "") + f"; one moment with {lead} (a statement bounds both by one window)"


def augment(rank: dict | None, profile: dict | None, observed: dict, facts, engine: str) -> tuple[dict, dict, list[str]]:
    """rank.json and profile.json with the observed candidates added: their tables' real definitions, a mechanical data
    profile for each table the agent's profile does not describe, and a fixture of each candidate's own. Copies; the
    files on disk are not changed. Returns (rank, profile, notes)."""
    rank = copy.deepcopy(rank) if rank else {"engine": engine, "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    profile = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    notes: list[str] = []
    have = {d["name"] for d in rank.get("table_definitions") or []}
    by_table = {t["name"]: t for t in profile.get("tables") or []}
    told: set[str] = set()
    real = facts.tables(engine)
    agent_tables = {t["name"] for t in profile.get("tables") or [] if t.get("basis") != "catalog, no agent"}
    for cand in observed.get("candidates") or []:
        if any(c.get("finding") == cand["finding"] for c in rank["candidates"]):
            continue
        cand = copy.deepcopy(cand)
        # which description each table's data comes from: the agent's profile where it has one, else the catalog alone
        cand.setdefault("observed", {})["profile_basis"] = {n: AGENT if n in agent_tables else CATALOG for n in cand.get("tables") or []}
        epochs = (cand.get("observed") or {}).get("epoch_columns") or {}
        rank["candidates"].append(cand)
        for name in cand.get("tables") or []:
            if name not in have:
                d = facts.definition(engine, name)
                if d:
                    rank["table_definitions"].append(d)
                    have.add(name)
            t = real.get(name) or {}
            cols = t.get("columns") or []
            names = {c["name"] for c in cols}
            if t and (name not in by_table or name not in agent_tables):
                # catalog only: the first candidate on the table builds it, a later one adds the columns it uses besides
                sorting = [s.strip() for s in re.split(r",\s*", t.get("sorting_key") or "") if s.strip()]
                lits = _literal_equalities(cand.get("baseline_sql") or "", names)
                # columns of the partition key: their distinct values multiply into the partitions, so together they make
                # about as many as the real table has (a guessed count per column would make one partition per row)
                keyed = [c["name"] for c in cols if c.get("in_partition_key") and not TIME_TYPE.match(base_type(c.get("type", "")))]
                used = _used_columns(cand.get("baseline_sql") or "", cols, sorting + keyed + [c["name"] for c in cols if c.get("in_partition_key")])
                last = sorting[-1] if sorting and DEDUPLICATING.search(t.get("engine") or "") else None
                per = max(round(int(t.get("partitions") or 1) ** (1 / len(keyed))), 1) if keyed else None
                timed, shares = time_shares(facts, engine, name)
                table = by_table.get(name)
                if table is None:
                    table = {"name": name, "rows": int(t.get("rows") or 0), "rows_basis": "real catalog", "rows_confidence": "high",
                             "basis": "catalog, no agent", "columns": [], "fixtures": [], "relations": []}
                described = {c["name"] for c in table["columns"] if not c.get("filler")}
                for c in used:
                    if c["name"] in described:
                        continue
                    spec = column_spec(c, int(t.get("rows") or 0), sorting=sorting, days_back=_days_back(t), literals=lits.get(c["name"]),
                                       unique=c["name"] == last, epoch=epochs.get(c["name"]), by_age=shares if c["name"] == timed else None)
                    if c["name"] in keyed and spec.get("kind") == "key":
                        spec["distinct"] = per
                        spec["source"] = SOURCE + f"; a column of the partition key: {per} values, so the partitions are about the real {t.get('partitions')}"
                    # a filler at the column's real size gives way to the column's own description
                    table["columns"] = [x for x in table["columns"] if x["name"] != c["name"]] + [spec]
                link_times(table, cand, name)
                profile_mod.apply_facts(table, engine, facts)        # safe again: the real sizes of the columns added
                if name not in by_table:
                    profile.setdefault("tables", []).append(table)
                    by_table[name] = table
                    notes.append(f"{name}: catalog only (no agent profile describes it): {len(table['columns'])} columns")
            elif name in by_table and t:
                # the agent's profile describes the table: its description is used. A column the statement compares with
                # literals, or reads as a time, that the profile does not describe is added, so the candidate's rows exist
                described = {c["name"] for c in by_table[name].get("columns") or []}
                for col, lits in _literal_equalities(cand.get("baseline_sql") or "", names).items():
                    if col not in described:
                        c = next(x for x in cols if x["name"] == col)
                        by_table[name]["columns"].append(column_spec(c, int(t.get("rows") or 0), sorting=[], days_back=30, literals=lits))
                        described.add(col)
                for col, unit in epochs.items():
                    if col not in described and col in names:
                        c = next(x for x in cols if x["name"] == col)
                        by_table[name]["columns"].append(column_spec(c, int(t.get("rows") or 0), sorting=[], days_back=30, literals=None, epoch=unit))
                if name not in told and name in agent_tables:
                    told.add(name)
                    notes.append(f"{name}: agent profile (profile.json) describes it; the statements production ran use it")
            if name in by_table:
                fx = fixture_for(cand, int(t.get("rows") or by_table[name].get("rows") or 0), cols)
                if fx:
                    by_table[name].setdefault("fixtures", []).append(fx)
        notes += link_joins(by_table, cand, agent_tables)
        notes += pin_join_keys(by_table, cand, {n: {c["name"]: c.get("type", "") for c in (real.get(n) or {}).get("columns") or []}
                                                for n in cand.get("tables") or []})
    return rank, profile, notes


def production(observed: dict) -> dict[str, dict]:
    """finding -> what the query log measured per run of the shape, for the fidelity grade and the fit (bench)."""
    out = {}
    for c in observed.get("candidates") or []:
        p = (c.get("observed") or {}).get("production")
        if p and p.get("rows_read_per_run") is not None:
            out[c["finding"]] = dict(p)
    return out
