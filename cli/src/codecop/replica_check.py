"""The automatic gates of a lead prover's replica (prover.py), before a measurement may count:

  cites     every statement of the schema and the programs carries `cite: path:line` (or `assume:` / `harness:`), and
            every cited line exists (heat.cited)
  keys      the unique keys of the tables the program writes equal the scan's inventory (`tables[].indexes`): none
            dropped (a dropped key fakes a duplicate); MongoDB's `_id` is unique by definition, never declared
  triggers  every trigger the repository's SQL files create on a written table, and not drop again, is in the replica
  bodies    a function or trigger body in the replica's schema is the text at its cite (comments and spacing aside)
  pkeys     the primary key of a table the program inserts into is declared as the inventory has it
  locks     a lock the code takes around a cited statement (a locking statement in a cited function, or a call before it
            of a function the inventory shows locking) is in the program: left out, it fakes lost updates and races

A gate that fails sets the measurement aside (the lead stays proposed, not measured); its text goes to the prover's
repair call. Keys the replica adds beyond the inventory are listed, never a failure: the inventory misses keys some ORMs
declare, and an added key can only hide a bug, not fake one. Read-only, no network.
"""

from __future__ import annotations

import re
from pathlib import Path

TAG = re.compile(r"^(--|//)\s*(cite|assume|harness)\s*:\s*(.*)$")
INLINE = re.compile(r"(--|//)\s*(cite|assume|harness)\s*:\s*([^\n]*)")
DB_OP = re.compile(r"\.\s*(?:find\w*|insert\w*|update\w*|delete\w*|replace\w*|count\w*|aggregate|distinct|bulkWrite|createIndex|"
                   r"createCollection|startTransaction|commitTransaction|abortTransaction|withTransaction)\s*\(")
TX_CONTROL = re.compile(r"pg_sleep|\bsleep\(|^(begin|commit|rollback|start\s+transaction|end)\b|"
                        r"\.\s*(?:startTransaction|commitTransaction|abortTransaction)\s*\(", re.I)
TOUCHES = re.compile(r"\b(from|into|update|delete|create|alter|drop|join|lock|truncate|copy|call|nextval|setval|pg_advisory\w*)\b", re.I)
SKIP_DIRS = {"node_modules", ".git", "vendor", "dist", "build", ".venv", "venv", "target", "__pycache__"}


def statements(text: str, js: bool) -> list[tuple[list[tuple[str, str]], str]]:
    """[(tags, statement)]: the cite/assume/harness comments just above (or on) each statement."""
    out, tags, cur = [], [], []
    for line in text.splitlines():
        s = line.strip()
        m = TAG.match(s)
        if m:
            tags.append((m.group(2), m.group(3).strip()))
            continue
        if not s or s.startswith(("--", "//")) or (s.startswith("\\") and not s.startswith("\\g")):
            continue
        tags += [(c.group(2), c.group(3).strip()) for c in INLINE.finditer(s)]
        cur.append(s)
        if js or s.rstrip().endswith((";", "\\gset", "\\g /dev/null")):
            stmt = " ".join(cur)
            if not js and stmt.count("$$") % 2 == 1:
                continue            # inside a function body: keep collecting
            out.append((tags, stmt))
            tags, cur = [], []
    if cur:
        out.append((tags, " ".join(cur)))
    return out


def _bare(name: str) -> str:
    return name.replace('"', "").replace("`", "").split(".")[-1].lower()


def written(program: str, js: bool) -> dict[str, dict]:
    """{table: {"ops": {insert, update, delete}, "cols": the columns an UPDATE sets, "*" for an insert}} of a program."""
    text = re.sub(r"--[^\n]*|//[^\n]*", "", program)
    out: dict[str, dict] = {}

    def add(t: str, op: str, cols: set[str]) -> None:
        got = out.setdefault(t, {"ops": set(), "cols": set()})
        got["ops"].add(op)
        got["cols"] |= cols
    if js:
        # db.coll.op(...), or through a session's database (sdb.coll.op), or getCollection("coll").op(...)
        for m in re.finditer(r"(?:\.getCollection\(\s*['\"](\w+)['\"]\s*\)|\b[A-Za-z_]\w*\.(?!getCollection\b)(\w+))\s*\.\s*(insert\w*|update\w*|"
                             r"replace\w*|delete\w*|findOneAndUpdate|findOneAndReplace|findOneAndDelete|findAndModify|bulkWrite)\s*\(", text):
            op = "delete" if "elete" in m.group(3) else "insert" if m.group(3).startswith("insert") else "update"
            add((m.group(1) or m.group(2)).lower(), op, {"*"})
        return out
    for m in re.finditer(r"\b((?:insert|replace)(?:\s+or\s+\w+)?\s+into|update(?:\s+or\s+\w+|\s+only)?|delete\s+from|merge\s+into)\s+([\w.\"]+)(.*?)(?=;|\\g|$)", text, re.I | re.S):
        kw, t, rest = m.group(1).lower(), _bare(m.group(2)), m.group(3)
        if t == "set":
            continue
        if kw.startswith(("insert", "replace", "merge")):
            add(t, "insert", {"*"})
            if re.search(r"\bdo\s+update\b", rest, re.I):
                add(t, "update", {"*"})
        elif kw.startswith("delete"):
            add(t, "delete", set())
        else:
            sets = re.search(r"\bset\b(.*?)(?:\bwhere\b|\bfrom\b|\breturning\b|$)", rest, re.I | re.S)
            cols = {c.lower() for c in re.findall(r"(?:^|,)\s*\"?(\w+)\"?\s*=", sets.group(1))} if sets else set()
            add(t, "update", cols or {"*"})
    return out


def uniques(schema: str, js: bool) -> dict[str, set[tuple]]:
    """{table: {unique column sets}} the replica's schema declares (primary keys aside)."""
    out: dict[str, set[tuple]] = {}
    if js:
        for m in re.finditer(r"(?:\.getCollection\(\s*['\"](\w+)['\"]\s*\)|\bdb\.(\w+))\s*\.\s*createIndex\(\s*\{([^}]*)\}\s*,\s*\{[^}]*"
                             r"\bunique\s*:\s*true", schema):
            cols = tuple(sorted(k.strip().strip("'\"").lower() for k in re.findall(r"['\"]?([\w.]+)['\"]?\s*:", m.group(3))))
            out.setdefault((m.group(1) or m.group(2)).lower(), set()).add(cols)
        return out
    s = re.sub(r"--[^\n]*", "", schema).replace('"', "").lower()

    def cols(txt: str) -> tuple:
        return tuple(sorted(c.strip().split()[0] for c in txt.split(",") if c.strip()))
    for m in re.finditer(r"create\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.]+)\s*\((.*?)\)\s*;", s, re.S):
        t, body = _bare(m.group(1)), m.group(2)
        got = out.setdefault(t, set())
        for u in re.finditer(r"unique\s*(?:nulls\s+not\s+distinct\s*)?\(([^)]*)\)", body):
            got.add(cols(u.group(1)))
        depth, cur, parts = 0, "", []
        for ch in body:
            depth += ch == "("
            depth -= ch == ")"
            if ch == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        parts.append(cur)
        for part in parts:
            cm = re.match(r"\s*(\w+)\s+[^\n]*?\bunique\b(?!\s*\()", part)
            if cm and cm.group(1) not in ("constraint", "unique", "primary"):
                got.add((cm.group(1),))
    for m in re.finditer(r"alter\s+table\s+(?:only\s+)?(?:if\s+exists\s+)?([\w.]+)\s+add\s+(?:constraint\s+\w+\s+)?unique\s*"
                         r"(?:nulls\s+not\s+distinct\s*)?\(([^)]*)\)", s):
        out.setdefault(_bare(m.group(1)), set()).add(cols(m.group(2)))
    for m in re.finditer(r"create\s+unique\s+index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?(?:[\w.]+\s+)?on\s+(?:only\s+)?([\w.]+)\s*"
                         r"(?:using\s+\w+\s*)?\(([^)]*)\)", s):
        out.setdefault(_bare(m.group(1)), set()).add(cols(m.group(2)))
    return out


def inventory_uniques(inv: dict) -> dict[str, set[tuple]]:
    out: dict[str, set[tuple]] = {}
    for t in (inv or {}).get("tables") or []:
        if not isinstance(t, dict) or not t.get("name") or t.get("test_only"):
            continue
        got = out.setdefault(_bare(t["name"]), set())
        for ix in t.get("indexes") or []:
            if ix.get("unique") and not ix.get("primary") and ix.get("columns") and not ix.get("where"):
                got.add(tuple(sorted(str(c).lower() for c in ix["columns"])))
    return out


def primary_keys(schema: str) -> dict[str, tuple]:
    """{table: primary key columns} the replica's SQL schema declares."""
    s = re.sub(r"--[^\n]*", "", schema).replace('"', "").lower()
    out: dict[str, tuple] = {}
    for m in re.finditer(r"create\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.]+)\s*\((.*?)\)\s*;", s, re.S):
        body = m.group(2)
        k = re.search(r"primary\s+key\s*\(([^)]*)\)", body) or re.search(r"(?:^|,)\s*(\w+)\s+[^,]*?\bprimary\s+key\b", body)
        if k:
            out[_bare(m.group(1))] = tuple(sorted(c.strip() for c in k.group(1).split(",") if c.strip()))
    for m in re.finditer(r"alter\s+table\s+(?:only\s+)?([\w.]+)\s+add\s+(?:constraint\s+\w+\s+)?primary\s+key\s*\(([^)]*)\)", s):
        out[_bare(m.group(1))] = tuple(sorted(c.strip() for c in m.group(2).split(",") if c.strip()))
    return out


LOCK_SQL = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bFOR\s+(?:KEY\s+)?SHARE\b|\bLOCK\s+TABLE\b|advisory\w*lock", re.I)


def lock_gaps(root: Path, before: str, inventory: dict) -> list[str]:
    """The locks the code takes around the statements the replica cites that its program leaves out: a locking
    statement of the inventory in a cited function, or a call before the cited statement of a function the inventory
    shows locking (a helper that locks a parent row), when the program takes no lock at all."""
    from .kinds.transaction.rules import _Source
    cited = set()
    for tags, _ in statements(before, False):
        for k, v in tags:
            if k == "cite" and v.split():
                m = re.match(r"(.+?):(\d+)", v.split()[0])
                if m:
                    cited.add((m.group(1), int(m.group(2))))
    sites = [s for s in (inventory or {}).get("call_sites") or [] if isinstance(s, dict) and not s.get("is_test") and s.get("file")]
    at = {(s["file"], int(s.get("line") or 0)): s for s in sites}
    fns = {(f, at[(f, ln)].get("symbol")) for f, ln in cited if (f, ln) in at and at[(f, ln)].get("symbol")}
    has_lock = bool(LOCK_SQL.search(re.sub(r"--[^\n]*", "", before)))
    out = [f"{s['file']}:{s['line']} ({s.get('symbol')})" for s in sites if (s["file"], s.get("symbol")) in fns
           and LOCK_SQL.search(s.get("sql") or "") and (s["file"], int(s.get("line") or 0)) not in cited and not has_lock]
    if not out and not has_lock and cited:
        src = _Source(root, inventory)
        if src.locker_call is not None:
            for f, ln in sorted(cited):
                lines = src.lines(f)
                lang = (at.get((f, ln)) or {}).get("language") or {"py": "python", "rb": "ruby", "go": "go", "java": "java"}.get(
                    f.rsplit(".", 1)[-1], "typescript")
                for i in range(src.start_of({"file": f, "line": ln, "language": lang}) - 1, min(ln - 1, len(lines))):
                    if src.locker_call.search(lines[i]) and not re.match(r"\s*(?:async\s+)?def\s", lines[i]):
                        out.append(f"{f}:{i + 1} ({lines[i].strip()[:60]})")
                        break
    return sorted(set(out))


def norm(text: str) -> str:
    """SQL text for comparison: comments, quotes, spacing, case, `or replace`, schema prefixes and procedure/function aside."""
    t = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S).lower().replace('"', "")
    t = re.sub(r"\bor\s+replace\b|\bif\s+not\s+exists\b|\bpublic\.", " ", t).replace("execute procedure", "execute function")
    return re.sub(r"[\s;]+", "", t)


def repo_triggers(root: Path, writes: dict[str, dict], limit_files: int = 4000) -> dict[str, tuple[str, str]]:
    """{trigger name: (table, path:line)} of the repository's SQL files: created on a table the program writes, firing on
    an operation it makes there, and not dropped after (files in path order, statements in file order)."""
    live: dict[str, tuple[str, str]] = {}
    seen = 0
    for p in sorted(root.rglob("*.sql")):
        if seen >= limit_files or any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        seen += 1
        try:
            text = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), p.read_text(errors="replace"))
        except OSError:
            continue
        for m in re.finditer(r"\b(create(?:\s+or\s+replace)?(?:\s+constraint)?\s+trigger\s+\"?(\w+)\"?\s+(?:before|after|instead\s+of)\s+"
                             r"([^;]*?)\bon\s+([\w.\"]+)|drop\s+trigger\s+(?:if\s+exists\s+)?\"?(\w+)\"?)", text, re.I | re.S):
            if m.group(2):
                t = _bare(m.group(4))
                events = {e for e in ("insert", "update", "delete") if re.search(rf"\b{e}\b", m.group(3), re.I)}
                if t in writes and events & writes[t]["ops"]:
                    live[m.group(2).lower()] = (t, f"{p.relative_to(root)}:{text.count(chr(10), 0, m.start()) + 1}")
            elif m.group(5):
                live.pop(m.group(5).lower(), None)
    return live


def _bodies(schema: str) -> list[tuple[str, str]]:
    """[(name, body)] of the functions the schema defines with a dollar-quoted body."""
    return [(m.group(1), m.group(3)) for m in re.finditer(
        r"create\s+(?:or\s+replace\s+)?function\s+([\w.\"]+)\s*\(.*?\bas\s+(\$\w*\$)(.*?)\2", schema, re.I | re.S)]


def check(root: Path, files: dict, js: bool, inventory: dict | None) -> dict:
    """{passed, problems[], counts{cites, assumes, bad_cites, untagged}, unique_missing[], unique_added[], triggers_missing[],
    bodies_changed[], written[]}. `files`: {schema, before, after, after_schema, ...} as text."""
    from .heat import cited
    root = Path(root)
    probs: list[str] = []
    n_cite = n_bad = n_untagged = 0
    for name in ("schema", "before", "after", "after_schema"):
        for tags, st in statements(files.get(name) or "", js):
            if js and not DB_OP.search(st):
                continue            # mongosh: only a line that reaches the database is a statement
            if not tags:
                # the fix's own statements cite nothing (they are not in the code); transaction control, think time and the
                # application's logic on psql variables (no table) are not statements of the code
                if name in ("after", "after_schema") or TX_CONTROL.search(st) or (not js and not TOUCHES.search(st)):
                    continue
                n_untagged += 1
                if n_untagged <= 6:
                    probs.append(f"{name}: statement with no cite, assume or harness tag: {st[:100]}")
                continue
            for k, v in tags:
                if k != "cite":
                    continue
                n_cite += 1
                if not cited(root, v.split()[0] if v.split() else ""):
                    n_bad += 1
                    if n_bad <= 6:
                        probs.append(f"{name}: the cited line does not exist: {v[:100]}")
    n_assume = sum(len(re.findall(r"(--|//)\s*assume\s*:", files.get(k) or "")) for k in FILES_TAGGED)
    writes = written(files.get("before") or "", js)
    rep = uniques(files.get("schema") or "", js)
    inv = inventory_uniques(inventory or {})
    if js:
        # MongoDB: `_id` is unique in every collection by definition and cannot be declared (createIndex refuses
        # `unique` on it), so it is never a key the replica dropped; its other unique indexes count as in SQL
        inv = {t: {u for u in keys if u != ("_id",)} for t, keys in inv.items()}
    missing, added, unknown = [], [], []
    for t, w in sorted(writes.items()):
        if t not in inv:
            unknown.append(t)
            continue
        # a key can refuse a write only when the program inserts a row or sets one of the key's columns
        missing += [f"{t}({', '.join(u)})" for u in sorted(inv[t] - rep.get(t, set())) if "*" in w["cols"] or set(u) & w["cols"]]
        added += [f"{t}({', '.join(u)})" for u in sorted(rep.get(t, set()) - inv[t])]
    if not js:
        # the primary key of a table the program inserts into: left out, it fakes duplicates as a dropped unique key does
        pks = primary_keys(files.get("schema") or "")
        for t, w in sorted(writes.items()):
            want = next((tuple(sorted(c.strip().strip('"`').lower() for c in str(x.get("primary_key") or "").split(",") if c.strip()))
                         for x in (inventory or {}).get("tables") or [] if isinstance(x, dict) and _bare(x.get("name") or "") == t
                         and x.get("primary_key") and not x.get("test_only")), ())
            # a surrogate `id` the database numbers refuses no duplicate the program writes: only a key of real columns,
            # and only when the replica declares none (a later migration may have changed which columns; its cite says)
            if want and want != ("id",) and "*" in w["cols"] and t not in pks and want not in rep.get(t, set()):
                missing.append(f"{t} primary key ({', '.join(want)})")
    if missing:
        probs.append("unique key(s) of a written table missing from the schema (the repository has them): " + "; ".join(missing))
    locks_missing = lock_gaps(root, files.get("before") or "", inventory or {}) if not js else []
    if locks_missing:
        probs.append("lock(s) the code takes around the cited statements missing from the program (the inventory shows them): "
                     + "; ".join(locks_missing[:5]))
    trig_missing = []
    if not js:
        schema_norm = (files.get("schema") or "").lower()
        for name, (t, at) in sorted(repo_triggers(root, writes).items()):
            if not re.search(rf"\btrigger\s+\"?{re.escape(name)}\"?\b", schema_norm):
                trig_missing.append(f"{name} on {t} ({at})")
        if trig_missing:
            probs.append("trigger(s) the repository creates on a written table missing from the schema: " + "; ".join(trig_missing))
    changed = []
    if not js:
        for tags, st in statements(files.get("schema") or "", js):
            for name, body in _bodies(st):
                at = next((v.split()[0] for k, v in tags if k == "cite" and v.split()), "")
                got = cited(root, at) if at else None
                if not got:
                    continue
                f = (root / got.rpartition(":")[0])
                try:
                    if norm(body) not in norm(f.read_text(errors="replace")):
                        changed.append(f"{_bare(name)} ({got})")
                except OSError:
                    continue
        if changed:
            probs.append("function body not as written at its cite (paraphrased or changed): " + "; ".join(changed))
    return {"passed": not probs, "problems": probs, "counts": {"cites": n_cite, "assumes": n_assume, "bad_cites": n_bad, "untagged": n_untagged},
            "written": sorted(writes), "unique_missing": missing, "unique_added": added, "not_in_inventory": unknown,
            "triggers_missing": trig_missing, "bodies_changed": changed, "locks_missing": locks_missing}


FILES_TAGGED = ("schema", "seed", "before", "after", "after_schema", "check", "oracle")
