"""check_then_debit: the code reads a value (a balance, stock, seats left), checks it in the application (`if balance <
amount`), then debits it with an atomic write that has no guard of its own (`UPDATE .. SET balance = balance - $1 WHERE
id = $2`). The write loses no update, but two requests at once both pass the check on the same value read: the second
debit goes past the limit the check was for (an overdraft, stock or seats below zero, a voucher spent twice).

The rule (free): in one function, a keyed SELECT returning column X of table T with no lock, then an UPDATE of T setting
`X = X - <value>`, keyed, whose WHERE does not test X, and between them a line that tests the value read (the variable
bound to X compared, or handed to a check). Not when a lock is taken in the function before the write, the block is
serializable or repeatable read, or the table checks X itself (`CHECK (x >= 0)`: the second debit fails).

The scenario (PostgreSQL): each row starts at one debit's worth; each session, per operation, picks one of `hot_rows`
fresh rows of that round, reads X by the row's key, and when X covers the debit (the application's check, modelled as
`X >= amount`), pauses `check_gap_ms` and runs the repository's write. Invariant: no row debited past its value (a
serial run debits each row once). Two fixes, both measured: the guard in the write (`.. AND X >= amount`, the code
treating no row changed as "not enough"), and a lock on the row before the read (SELECT .. FOR UPDATE in one
transaction). The read is the value of the row the write changes, by its key (the repository's read is shown).
"""

from __future__ import annotations

import re

from .bind import Unbound, analyze, named, quote
from .schedule import Program

DEBIT = r'"?{c}"?\s*=\s*(?:"?\w+"?\.)?"?{c}"?\s*-\s*'
# a line that tests the value read: compared, or handed to a check
CHECKED = re.compile(r"(?<![=\-<>])[<>]=?(?![=>])|\b(?:if|unless|guard|assert|require|ensure)\b|"
                     r"\b\w*(?:suffic|enough|valid|check|ensure|assert|require|limit|exceed|available|afford)\w*\s*[(!]", re.I)
CONSTRAINT = r"CHECK\s*\(\s*\(?\s*\"?{c}\"?\s*>=?\s*0"


def _set_clause(sql: str) -> str:
    m = re.search(r"\bSET\b(.*?)(?:\bWHERE\b|$)", sql or "", re.I | re.S)
    return m.group(1) if m else ""


def _where(sql: str) -> str:
    m = re.search(r"\bWHERE\b(.*?)(?:\bRETURNING\b|$)", sql or "", re.I | re.S)
    return m.group(1) if m else ""


def debited(sql: str) -> list[str]:
    """The columns the UPDATE sets to themselves minus a value."""
    sets = _set_clause(sql)
    return [c for c in dict.fromkeys(re.findall(r'"?(\w+)"?\s*=', sets)) if re.search(DEBIT.format(c=re.escape(c)), sets, re.I)]


def _names(lines: list[str], read_line: int, read_sql: str, col: str) -> list[str]:
    """How the code names the value read: `row.col` / `row["col"]` of the variable bound to the read, a name the
    read's column binds by position (`let (id, balance) = ..`, `.Scan(&id, &balance)`), or a destructured `{ col }`."""
    from .rules import BOUND
    at = read_line - 1
    if not 0 <= at < len(lines):
        return []
    head = re.split(r"\bFROM\b", read_sql or "", maxsplit=1, flags=re.I)[0]
    head = re.sub(r"^\s*SELECT\s+(?:DISTINCT\s+)?", "", head, flags=re.I)
    items, depth, cur = [], 0, ""
    for ch in head:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            items.append(cur)
            cur = ""
        else:
            cur += ch
    items.append(cur)
    pos = next((i for i, x in enumerate(items) if re.search(rf"(?<![\w]){re.escape(col)}\b", x, re.I)), None)
    out = []
    window = "\n".join(lines[max(0, at - 3):at + 1])
    tup = None
    for m in re.finditer(r"\blet\s+(?:mut\s+)?\(([^)]*)\)\s*=|^\s*\(?([\w\s,]+?)\)?\s*:?=(?!=)", window, re.M):
        tup = [x.strip().lstrip("&").split(":")[0].strip() for x in (m.group(1) or m.group(2) or "").split(",")]
    if tup and pos is not None and pos < len(tup) and len(tup) == len(items) and re.fullmatch(r"\w+", tup[pos] or ""):
        out.append(re.escape(tup[pos]))
    after = "\n".join(lines[at:at + 12])
    scan = re.search(r"\.Scan\(([^)]*)\)", after)
    if scan and pos is not None:
        args = [x.strip().lstrip("&") for x in scan.group(1).split(",")]
        if pos < len(args) and re.fullmatch(r"[\w.]+", args[pos]):
            out.append(re.escape(args[pos]))
    var = next((m.group(1) for p in BOUND if (m := p.search(lines[at]))), None)
    if var and var not in ("err", "error", "_"):
        want = col.replace("_", "")
        out.append(rf"{re.escape(var)}\s*(?:\?\.|\.|\[\s*['\"])\s*(?i:{'_?'.join(want)})\b")
    for m in re.finditer(r"\{([^}]*)\}\s*=", window):
        for part in m.group(1).split(","):
            k, _, alias = part.partition(":")
            if k.strip().replace("_", "").lower() == col.replace("_", "").lower():
                out.append(re.escape((alias or k).strip()))
    return out


def candidates(idx, inventory: dict, blocks: list[dict], src, catalog: dict | None, make, counts: dict) -> list[dict]:
    """Rule candidates (`idx` rules.Index, `src` rules._Source, `make` rules.candidate)."""
    from .bind import definition
    from .rules import RMW_KEYED, bare, lock_of, step_of

    def bump(k: str) -> None:
        counts[k] = counts.get(k, 0) + 1

    in_block = {}
    for b in blocks:
        for st in b.get("steps") or []:
            if not st.get("via"):
                in_block[(b["file"], st["line"])] = b
    out = []
    for file, qs in idx.by_file.items():
        for w in qs:
            if (w.get("statement") or "") != "update" or (w.get("engine") or "") not in ("postgres", "") or not w.get("symbol"):
                continue
            cols = debited(w.get("sql") or "")
            if not cols or not RMW_KEYED.search(w.get("sql") or ""):
                continue
            T = bare((w.get("writes") or w.get("tables") or [""])[0])
            where = _where(w.get("sql") or "")
            for col in cols:
                if re.search(rf'"?{re.escape(col)}"?\s*(?:[<>]=?|-)|\bGREATEST\s*\(', where, re.I):
                    bump("already_safe.debit_guarded")          # the write tests the value itself
                    continue
                reads = [r for r in idx.of_function(file, w["symbol"]) if (r.get("statement") or "") == "select"
                         and (r.get("line") or 0) < (w.get("line") or 0) and bare((r.get("tables") or [""])[0]) == T
                         and re.search(rf"(?<![\w])\"?{re.escape(col)}\b", re.split(r"\bFROM\b", r.get("sql") or "", flags=re.I)[0], re.I)]
                if not reads:
                    continue
                r = reads[-1]
                if lock_of(r.get("sql") or ""):
                    bump("already_safe.debit_locked")
                    continue
                b = in_block.get((file, r["line"])) or in_block.get((file, w["line"]))
                if b and (b.get("isolation") or "").upper().startswith(("SERIALIZABLE", "REPEATABLE")):
                    bump("already_safe.debit_serializable")
                    continue
                if src.locked_before(r, w["line"]):
                    bump("already_safe.debit_locked")
                    continue
                d = definition(T, inventory, catalog, "postgres") or {}
                if re.search(CONSTRAINT.format(c=re.escape(col)), d.get("create_sql") or "", re.I):
                    bump("already_safe.debit_check_constraint")   # the second debit fails on the table's own check
                    continue
                lines = src.lines(file)
                names = _names(lines, int(r["line"]), r.get("sql") or "", col)
                between = lines[int(r.get("end_line") or r["line"]):int(w["line"]) - 1]
                test = next((i for i, ln in enumerate(between) if CHECKED.search(ln) and any(re.search(rf"(?<![\w$]){n}", ln) for n in names)), None)
                if test is None:
                    bump("debit_value_not_checked")
                    continue
                line_t = int(r.get("end_line") or r["line"]) + test + 1
                out.append(make("check_then_debit", file=file, line=r["line"], symbol=w["symbol"], text=f"{r.get('sql')}|{w.get('sql')}",
                                engine="postgres", site=None,
                                why=f"reads {T}.{col}, checks it in the application (line {line_t}), then debits it with a write that "
                                    f"does not check it again: two requests at once both pass the check",
                                read_sql=r.get("sql"), write_sql=w.get("sql"), column=col, tables=[T], origin_site=r.get("id"),
                                check_line=line_t, steps=[step_of(r), {"line": line_t, "op": "other", "what": "check"}, step_of(w)]))
    return out


# --- the scenario's facts (plan.py) -------------------------------------------------------------------------------------

def facts(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .check_insert import values_named
    from .plan import Seeder, _seed_table
    if engine != "postgres":
        raise Unbound("modelled on PostgreSQL only")
    names: dict[str, str] = {}
    wsql, _ = named(values_named(cand.get("write_sql") or "", names))
    w = analyze(wsql, engine)
    T, col = w["main"], cand["column"]
    seeder = Seeder(inventory, catalog, engine)
    c = seeder.col(T, col)
    if c["family"] != "int":
        raise Unbound(f"{T}.{col} is not a number")
    set_cols = {s["column"].lower() for s in w["set"]}
    keys = [n for n, p in w["params"].items() if p.get("column") and p.get("op") == "eq" and p["column"].lower() not in set_cols]
    if len(keys) != 1:
        raise Unbound("the write is not keyed by one column")
    key = w["params"][keys[0]]["column"]
    expr = next((s["expr"] for s in w["set"] if s["column"].lower() == col.lower()), "")
    amount = [n for n in re.findall(r"%\((\w+)\)s", expr)]
    if len(amount) != 1:
        raise Unbound("the debit is not one value")
    params = {}
    for n, p in w["params"].items():
        if n in keys or n in amount:
            continue
        if p.get("column"):
            params[n] = seeder.const(p["table"], p["column"])
        else:
            raise Unbound(f"placeholder :{n} of the write is not bound")
    hot = int(settings.get("hot_rows") or 2)
    rounds = int(settings.get("operations") or 20) + 1
    seeder.consts[(T.lower(), col.lower())] = 0
    setup = seeder.setup([T]) + [_seed_table(seeder, T, hot * rounds, [], unique={key.lower()})]
    k, a = keys[0], amount[0]
    write = re.sub(rf":{re.escape(k)}\b", ":k", re.sub(rf":{re.escape(a)}\b", ":d", wsql))
    m = re.search(r"\s+RETURNING\b.*$", write, re.I | re.S)
    head, tail = (write[:m.start()], write[m.start():]) if m else (write.rstrip().rstrip(";"), "")
    # the fix as the repository writes it: its own placeholders
    orig = (cand.get("write_sql") or "").rstrip().rstrip(";")
    tok = re.search(DEBIT.format(c=re.escape(col)) + r"(\$\d+|\?|%s|:\w+|@\w+|%\(\w+\)s|«[^»]*»)", orig, re.I)
    ktok = re.search(rf'\bWHERE\b.*?"?{re.escape(key)}"?\s*=\s*(\$\d+|\?|%s|:\w+|@\w+|%\(\w+\)s|«[^»]*»)', orig, re.I | re.S)
    om = re.search(r"\s+RETURNING\b.*$", orig, re.I | re.S)
    oh, ot = (orig[:om.start()], orig[om.start():]) if om else (orig, "")
    guarded_text = f"{oh} AND {col} >= {tok.group(1)}{ot}" if tok else ""
    lock_text = f"SELECT {col} FROM {T} WHERE {key} = {ktok.group(1)} FOR UPDATE" if ktok else ""
    return {"_extracted": True, "table": T, "key": key, "col": col, "setup": setup, "params": params, "hot_rows": hot,
            "guarded_text": guarded_text, "lock_text": lock_text,
            "keys_sql": f'SELECT "{key}" FROM {quote(T)} ORDER BY 1', "read_sql": f'SELECT "{col}" FROM {quote(T)} WHERE "{key}" = :k',
            "write_sql": write, "guarded_sql": f'{head} AND "{col}" >= :d{tail}', "read_text": cand.get("read_sql") or "",
            "write_text": cand.get("write_sql") or "", "gap_ms": settings.get("check_gap_ms"),
            "value_texts": {n: t for t, n in names.items()}}


# --- the scenario (scenarios.py) ------------------------------------------------------------------------------------------

DEBIT_AMOUNT = 100


def build_scenario(f: dict):
    from .scenarios import Scenario, qi, series, session_keys
    if not f.get("write_sql"):                     # modelled: the shape on the table's name
        t = f.get("table") or "codecop_accounts"
        hot = int(f.get("hot_rows") or 2)
        f = {**f, "table": t, "key": "id", "col": "balance", "params": {},
             "setup": [f"CREATE TABLE {qi(t)} (id bigint PRIMARY KEY, balance bigint NOT NULL)",
                       f"INSERT INTO {qi(t)} (id, balance) SELECT x, 0 FROM {series('postgres', hot * 21)}"],
             "keys_sql": f"SELECT id FROM {qi(t)} ORDER BY 1", "read_sql": f"SELECT balance FROM {qi(t)} WHERE id = :k",
             "write_sql": f"UPDATE {qi(t)} SET balance = balance - :d WHERE id = :k",
             "guarded_sql": f"UPDATE {qi(t)} SET balance = balance - :d WHERE id = :k AND balance >= :d"}
    T, col = f["table"], f["col"]
    hot = int(f.get("hot_rows") or 2)
    gap = float(f.get("gap_ms") if f.get("gap_ms") is not None else 1)
    sessions, ops = int(f.get("sessions") or 8), int(f.get("operations") or 20)
    params = dict(f.get("params") or {})
    d = DEBIT_AMOUNT
    start = [f'UPDATE {qi(T)} SET "{col}" = {d}']
    over_sql = (f'SELECT coalesce(sum(greatest(0, round(({d} - "{col}") / {d}.0) - 1)), 0), '
                f'coalesce(sum(round(({d} - "{col}") / {d}.0)), 0) FROM {qi(T)}')

    def program(mode: str) -> Program:
        def step(s, i, k):
            keys = session_keys(s, f, [])
            row = keys[(k * hot + s.rng.randrange(hot)) % len(keys)]      # a fresh row each round, shared by the sessions that draw it
            if mode == "lock":
                s.begin()
            got = s.q(f["read_sql"] + (" FOR UPDATE" if mode == "lock" else ""), {"k": row})
            value = got[0][0] if got and got[0] else None
            if value is not None and float(value) >= d:            # the application's check
                s.call(gap)
                s.q(f["guarded_sql"] if mode == "guard" else f["write_sql"], {**params, "k": row, "d": d})
            if mode == "lock":
                s.commit()
            return True

        def check(c, sessions_):
            over, debits = c.run(over_sql)[0]
            over = int(over or 0)
            return {"over_limit": over, "debits": int(debits or 0)}, over, over == 0
        return Program(setup=list(f["setup"]) + start, step=step, check=check)

    read_text, write_text = f.get("read_text") or f["read_sql"], f.get("write_text") or f["write_sql"]
    return Scenario("check_then_debit", "postgres", {"before": program("none"), "after": program("guard"), "after_lock": program("lock")},
                    invariant="no row debited past its value", statements="extracted" if f.get("_extracted") else "modelled",
                    sessions=sessions, operations=ops, think_ms=gap, hot_rows=hot, of=sessions * ops,
                    fix={"change": "guarded_debit",
                         "before": f"{read_text}\n-- checked in the application\n{write_text}",
                         "after": f"-- either: the write checks the value itself; no row changed means not enough\n"
                                  f"{f.get('guarded_text') or f['guarded_sql'].replace(':d', ':amount')}\n"
                                  f"-- or: the row locked before the read, in one transaction\nBEGIN;\n"
                                  f"{f.get('lock_text') or f['read_sql'] + ' FOR UPDATE'};\n"
                                  f"-- checked in the application\n{write_text}\nCOMMIT;"},
                    tradeoff="With the guard in the write the code must treat no row changed as a refusal (it no longer learns it from "
                             "the read); a lock makes requests for one row wait for each other.",
                    compared="debits past each row's value")
