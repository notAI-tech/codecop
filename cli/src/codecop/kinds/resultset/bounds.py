"""The most rows a read can return by the table's own definition: its unique keys (PRIMARY KEY, UNIQUE, unique indexes)
and the CHECK constraints that pin a column to one value or a short list.

A unique key whose every column is fixed by an equality in the read, or can take only the values a CHECK lists, bounds the
result: `id INTEGER PRIMARY KEY CHECK (id = 1)` is a one-row table; `WHERE owner_id = ?` with `UNIQUE (owner_id, kind)`
and `CHECK (kind IN ('a', 'b'))` returns at most two rows. Such a read is never sized at an assumed table size.

Read from the CREATE TABLE text at the table's `defined_at` and the inventory's indexes; nothing is run.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text

CHECK = re.compile(r"\bCHECK\s*\(\s*[`\"]?(\w+)[`\"]?\s*(?:=\s*('[^']*'|-?\d+)|IN\s*\(([^()]*)\))\s*\)", re.I)
WHERE = re.compile(r"\bWHERE\b(.*?)(?=\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|\bHAVING\b|\bFOR\s+UPDATE\b|$)", re.I | re.S)
VALUE = r"(?:«[^«»]*»|\?|:\w+|\$\d+|%s|%\(\w+\)s|@\w+|#\{[^{}]*\}|'[^']*'|-?\d+(?:\.\d+)?)"
EQUAL = re.compile(rf"^\(*\s*(?:[`\"\w]+\.)?[`\"]?(\w+)[`\"]?\s*=\s*{VALUE}\s*\)*$", re.S)
# MyBatis Generator's Example criteria: `example.createCriteria().andNameEqualTo(name)`
CRITERIA_EQUAL = re.compile(r"\.and([A-Z]\w*?)EqualTo\s*\(")
CRITERIA_OR = re.compile(r"\.or\s*\(")
# a read narrowed in code where the linked statement text shows no WHERE (Example criteria, query wrappers)
NARROWED = re.compile(r"\.and[A-Z]\w*\s*\(|\.(?:eq|ne|in|like|between|ge|gt|le|lt)\s*\(")


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def create_text(root, table: dict | None) -> str:
    """The CREATE TABLE statement of an inventory table, read at its first `defined_at` ('' when it is not SQL text)."""
    for at in (table or {}).get("defined_at") or []:
        rel, _, line = str(at).rpartition(":")
        src = read_text(Path(root) / rel) if rel and line.isdigit() else ""
        if not src:
            continue
        start = sum(len(x) + 1 for x in src.split("\n")[: int(line) - 1])
        m = re.compile(r"\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\b", re.I).search(src, max(0, start - 1), start + 400)
        if not m:
            continue
        depth, i = 0, src.find("(", m.end())
        if i < 0:
            continue
        for j in range(i, min(len(src), i + 20000)):
            depth += {"(": 1, ")": -1}.get(src[j], 0)
            if depth == 0:
                return src[m.start(): j + 1]
    return ""


def equal_columns(sql: str, code: str = "") -> set[str]:
    """Columns the read fixes to one value: `col = <parameter or literal>` terms of a WHERE that is only ANDs, and the
    Example criteria of the code around a mapper call."""
    out: set[str] = set()
    m = WHERE.search(sql or "")
    if m and not re.search(r"\bOR\b|\bJOIN\b", sql or "", re.I):
        for term in re.split(r"\bAND\b", m.group(1), flags=re.I):
            e = EQUAL.match(term.strip())
            if e:
                out.add(e.group(1).lower())
    if code and not CRITERIA_OR.search(code):
        out |= {_snake(x) for x in CRITERIA_EQUAL.findall(code)}
    return out


def max_rows(root, table: dict | None, sql: str, code: str = "") -> tuple[int, str] | None:
    """(the most rows the read returns, the key that says so), or None when the table's definition does not bound it."""
    if not table:
        return None
    text = create_text(root, table)
    keys: list[tuple[frozenset, str]] = []
    values: dict[str, int] = {}
    if text:
        from ...deffit import unique_sets
        keys += [(k, "") for k in unique_sets({"create_sql": text, "name": table.get("name") or ""})]
        for c in CHECK.finditer(text):
            n = 1 if c.group(2) is not None else len([x for x in c.group(3).split(",") if x.strip()])
            if n:
                values[c.group(1).lower()] = min(n, values.get(c.group(1).lower(), n))
    for ix in table.get("indexes") or []:
        if (ix.get("unique") or ix.get("primary")) and ix.get("columns"):
            keys.append((frozenset(str(c).lower() for c in ix["columns"]), _norm(ix.get("where"))))
    pk = [c.strip().strip('"`').lower() for c in str(table.get("primary_key") or "").split(",") if c.strip()]
    if pk and not table.get("engine") and all(re.fullmatch(r"\w+", c) for c in pk):
        # a key the ORM's schema states (Drizzle .primaryKey(), Prisma @id); never ClickHouse's, which is not unique
        keys.append((frozenset(pk), ""))
    equal = equal_columns(sql, code)
    best = None
    for cols, where in keys:
        if not cols or any(c.startswith("expr:") for c in cols) or (where and where not in _norm(sql)):
            continue
        n = 1
        for c in cols:
            if c in equal:
                continue
            if not values.get(c):
                n = 0
                break
            n *= values[c]
        if n and (best is None or n < best[0]):
            best = (n, f"unique ({', '.join(sorted(cols))})")
    return best


# --- a whole result in one response that is small by what it reads ---------------------------------------------------------
# a table the code treats as growing without end: its rows per parent are not small. The table's noun is its last word
# (`conversation_notes` are notes, `event_types` are types)
GROWING = re.compile(r"(?:^|_)(?:logs?|audits?|events?|activit(?:y|ies)|histor(?:y|ies)|messages?|notifications?|transactions?|"
                     r"entries|metrics?|traces?|spans?|deliver(?:y|ies)|attempts?|jobs?|runs?|views?|clicks?|visits?|sessions?|"
                     r"conversations?|threads?|comments?|chats?)$", re.I)
# one parent's rows: an equality on a key that names an owner (a foreign key, a tenant, a user)
OWNER = re.compile(r"(?:_id|_uuid|_key)$|^(?:owner|user|org|organi[sz]ation|tenant|account|project|team|workspace|company|parent|"
                   r"customer|member|employee|group|site|campaign|board|list)(?:_?(?:id|uuid|key|slug|name))?$", re.I)
# a table of names to choose from, written by an administrator: reference data
REFERENCE = re.compile(r"(?:^|_)(?:categor(?:y|ies)|departments?|roles?|permissions?|types?|kinds?|status(?:es)?|stages?|columns?|labels?|"
                       r"tags?|countries|currenc(?:y|ies)|languages?|locales?|plans?|tiers?|settings?|configs?|options?|units?|"
                       r"priorit(?:y|ies)|regions?|timezones?|providers?|templates?|levels?|positions?|titles?)$", re.I)
EXPORT = re.compile(r"(?i)export|download|backup|dump|archive|\.csv\b|\.xlsx?\b|/feed\b|sitemap|takeout")


# an ORM condition kept as code in the statement text («...»): `eq(t.col, v)`, or a scoping helper whose first argument is
# a column (`forTenant(t.tenantId, tenantId, ...)`)
PLACEHOLDER = re.compile(r"«([^«»]*)»")
ORM_EQ = re.compile(r"\beq\(\s*[\w$.]+\.(\w+)\s*,")
SCOPE_HELPER = re.compile(r"^\s*[\w$]+\(\s*[\w$]+(?:\.[\w$]+)*\.(\w+)\s*,")


def code_equal_columns(sql: str) -> set[str]:
    """Columns an ORM condition written as code in the WHERE fixes to one value (no `or(` in it, no OR around it)."""
    m = WHERE.search(sql or "")
    if not m or re.search(r"\bOR\b", m.group(1)):
        return set()
    out: set[str] = set()
    for p in PLACEHOLDER.findall(m.group(1)):
        if re.search(r"\bor\(", p):
            continue
        out |= {_snake(c) for c in ORM_EQ.findall(p)}
        h = SCOPE_HELPER.match(p)
        if h:
            out.add(_snake(h.group(1)))
    return out


def top_limit(sql: str) -> bool:
    """The statement itself has a LIMIT (or FETCH FIRST), not only a subquery in its select list or its joins."""
    flat, prev = str(sql or ""), None
    while prev != flat:
        prev, flat = flat, re.sub(r"\([^()]*\)", " ", flat)
    return bool(re.search(r"\bLIMIT\b|\bFETCH\s+(?:FIRST|NEXT)\b", flat, re.I))


AGGREGATE = re.compile(r"\b(?:count|sum|avg|min|max|bool_and|bool_or|every|array_agg|string_agg|jsonb?_agg|jsonb?_object_agg|"
                       r"group_concat|uniq\w*|argMax|argMin|groupArray\w*|anyLast|any|countIf|sumIf|avgIf|minIf|maxIf|uniqIf)\s*\(", re.I)


def _without_subqueries(sql: str) -> str:
    """The statement with every parenthesised SELECT / WITH (a subquery, a CTE's body) left out, function calls kept."""
    out, stack, text = [], [], str(sql or "")
    for i, ch in enumerate(text):
        if ch == "(":
            stack.append(bool(re.match(r"\s*(?:SELECT|WITH)\b", text[i + 1:i + 40], re.I)) or bool(stack and stack[-1]))
            if not stack[-1]:
                out.append(ch)
            continue
        if ch == ")" and stack:
            if not stack.pop():
                out.append(ch)
            continue
        if not (stack and stack[-1]):
            out.append(ch)
    return "".join(out)


def one_row(sql: str) -> bool:
    """The statement returns one row by its own shape: an aggregate in its select list with no GROUP BY (no set
    operation, no window), whatever the table holds (`SELECT count(*) ..`, `SELECT max(at) ..`)."""
    top = _without_subqueries(sql)
    m = re.search(r"\bSELECT\b(.*?)(?:\bFROM\b|$)", top, re.I | re.S)
    if not m or not AGGREGATE.search(m.group(1)):
        return False
    return not re.search(r"\bGROUP\s+BY\b|\bUNION\b|\bINTERSECT\b|\bEXCEPT\b|\bOVER\b|\bARRAY\s+JOIN\b|\bGROUPING\s+SETS\b", top, re.I)


def low_value(sql: str, tables: list, site: dict, code: str = "") -> str:
    """Why a result returned whole is small or meant to be whole ('' when it is neither): an endpoint whose purpose is to
    return everything (export, download, backup, by route or function name); rows bounded by one parent (an equality on an
    owner or foreign-key column) of a table not treated as growing; a reference table. A list with no such bound (every
    user, every key) or of a growing table (logs, events, activity) stays a risk."""
    names = " ".join([str(site.get("function") or ""), str(site.get("symbol") or "")]
                     + [str((o or {}).get("name") or "") for o in site.get("origins") or [] if isinstance(o, dict)])
    if EXPORT.search(names):
        return "an export or download endpoint: returning everything is its purpose"
    table = _snake(str((tables or [""])[0]).split(".")[-1].strip('"`'))
    if GROWING.search(table):
        return ""
    owner = sorted(c for c in equal_columns(sql, code) | code_equal_columns(sql) if OWNER.search(c) and c.lower() != "id")
    if owner:
        return f"bounded by one {owner[0]}: one parent's rows, not the table"
    if REFERENCE.search(table) and not WHERE.search(sql or ""):
        return f"a reference table ({table}): a short list by what it holds"
    return ""


# --- a table a person fills by hand (settings, profiles, a list of servers) ----------------------------------------------
REFERENCES = re.compile(r"\bREFERENCES\s+[`\"]?(?:\w+\.)?[`\"]?(\w+)", re.I)
BACKGROUND = {"job", "consumer", "cron", "workflow", "activity", "main", "cli", "worker", "schedule", "task", "queue"}


def _inserts(inventory: dict, table: str) -> list[dict]:
    """The application's INSERTs into the table discovery found (test code and migrations left out)."""
    t = short_name(table)
    return [q for q in (inventory or {}).get("call_sites") or [] if str(q.get("statement") or "").lower() in ("insert", "upsert")
            and t in {short_name(x) for x in q.get("tables") or []} and not q.get("is_test") and q.get("role") not in ("test", "migration")]


def short_name(name) -> str:
    return _snake(str(name or "").split(".")[-1].strip('"`'))


# INSERT ... SELECT * FROM json_populate_record(NULL::t, body): one object written as one row (discover/postgrest.py)
ONE_RECORD = re.compile(r"\bINSERT\b[^;]*?\bSELECT\s+\*\s+FROM\s+json_populate_record\s*\(", re.I | re.S)


def _by_hand(q: dict, untraced: bool = False) -> bool:
    """One row written by a request: not in a loop (here or up the call chain), reached only from HTTP entries, VALUES of
    one row. `untraced`: an insert no entry point was traced to (browser code, a handler the trace missed) counts too."""
    kinds = {(o or {}).get("kind") for o in q.get("origins") or [] if isinstance(o, dict)}
    sql = str(q.get("sql") or "")
    return (bool(kinds) or (untraced and not int(q.get("origin_count") or 0))) and kinds <= {"http"} and not (q.get("in_loop") or q.get("loop_depth") or q.get("loop_context")) \
        and not re.search(r"\)\s*,\s*\(", sql.split("VALUES", 1)[-1] if re.search(r"\bVALUES\b", sql, re.I) else "") \
        and (not re.search(r"\bINSERT\b[^;]*?\bSELECT\b", sql, re.I | re.S) or ONE_RECORD.search(sql) is not None)


def _written_in_background(inventory: dict, table: str) -> bool:
    for q in _inserts(inventory, table):
        kinds = {(o or {}).get("kind") for o in q.get("origins") or [] if isinstance(o, dict)}
        if q.get("in_loop") or q.get("loop_depth") or q.get("loop_context") or kinds & BACKGROUND:
            return True
    return False


def hand_filled(root, inventory: dict, tables: list, untraced: bool = False) -> str:
    """Why every table of the read is small by how it is written ('' when one is not): each INSERT discovery found for it
    is one row from an HTTP entry (none in a loop, a job, a consumer, an import or a start-up), it is not a table the
    code treats as growing, and none of its foreign keys points to a table written from a loop or a job (a child of
    imported rows grows with them). A table with no INSERT found is not known to be small."""
    by_name = {short_name(t.get("name")): t for t in (inventory or {}).get("tables") or [] if isinstance(t, dict)}
    names = [short_name(t) for t in tables or [] if t]
    if not names:
        return ""
    for t in names:
        if GROWING.search(t):
            return ""
        ins = _inserts(inventory, t)
        if not ins or not all(_by_hand(q, untraced) for q in ins):
            return ""
        parents = {short_name(x) for x in REFERENCES.findall(create_text(root, by_name.get(t)))} - {t}
        if any(_written_in_background(inventory, p) for p in parents):
            return ""
    return f"a table filled by hand ({', '.join(names[:2])}): every insert found is one row from a request"


# --- a paged form of the same read beside it ----------------------------------------------------------------------------
FUNC_NAME = re.compile(r"\bfunc\s*(?:\([^()]*\)\s*)?(\w+)\s*[(\[]|\bfunction\s*\*?\s*([\w$]+)\s*\(|"
                       r"\b(?:const|let)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:\([^()]*\)|[\w$]+)\s*=>|^\s*(?:async\s+)?([\w$]+)\s*\([^()]*\)\s*[:{]", re.M)
PAGE_WORD = re.compile(r"(?i)pag(?:e[ds]?|inated?)|cursor|chunk")


def paged_sibling(root, file: str, names: list[str]) -> str:
    """A function in the statement's file whose name is one of `names` with a page word added (`ListPageOfOrders` beside
    `ListOfOrders`, `listItemsPaged` beside `listItems`): a paged form of the same read exists ('' when none)."""
    from pathlib import Path
    src = read_text(Path(root) / file) if file else ""
    plain = {re.sub(r"[^a-z0-9]", "", n.lower()) for n in names if n}
    if not src or not plain:
        return ""
    for m in FUNC_NAME.finditer(src):
        n = next((g for g in m.groups() if g), "")
        if n and PAGE_WORD.search(n) and re.sub(r"[^a-z0-9]", "", PAGE_WORD.sub("", n).lower()) in plain:
            return n
    return ""
