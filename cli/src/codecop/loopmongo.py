"""MongoDB: a read or a write per item of a loop, against one batched command (MONGODB.md 3.2).

patterns.py finds the loop from the inventory alone (loop_context, statement, tables). The batched form and its run need
the command, which is JSON here, not SQL: loopbench.prepare hands a read member on engine `mongodb` to `prepare_read`,
loopwrites.prepare a write member to `prepare_write`; loopbench.run_plan and loopwrites.run_plan hand the plans to
`run_read` / `run_write`. Results take loopbench's and loopwrites' shapes, so their outcomes, reasons, words and loopworth
apply unchanged.

The batched form, by rule (one command per `chunk_size` items):

  find / findOne / findById, one field equal to the item, no skip   `{field: {$in: items}}`; a findOne only when the
                                                                    field (with the other equalities) is unique
  the same with limit 1 on a field that is not unique               aggregate: $match with $in, the sort, $group by the
                                                                    field keeping $first, the projection under it
  countDocuments, one field equal to the item                       aggregate: $match with $in ($unwind and $match again
                                                                    when the field is an array), $group by the field
                                                                    with a count; an item with no group counts 0
  updateOne / updateMany / findOneAndUpdate / deleteOne /           one command holding the same N statements
  deleteMany / create / insertMany per item                         (Model.bulkWrite / insertMany, ordered: false)

Which field takes the item: the filter's only run-time value; else the one whose text names the loop's variable or a
name the loop's body derives from it (one call down: the parameter the loop hands it to). The item reaching two fields
(a composite key) or a range is refused for a read, as on SQL. A write's statements are sent as they are, so a write
needs to know only which values change per item.

Values: one document of the heaviest combination of the filter's other equalities binds the values that do not change
per item; the items are values the collection holds under those filters, a share that holds none, and one listed twice.
A write's item i takes its filter's values from one document and its update's values from the next, a share of them a
key the collection does not hold (an upsert then inserts).

Same output. A read: every item's documents by value (canonical JSON, order-insensitive), its own command's against the
batch's documents for it. A write: each side on its own scratch copy of the collection, indexes included; afterwards the
documents the loop targets (any item's filter; the whole collection for an insert) are hashed with the fields the server
stamps left out (Mongoose's updatedAt, an _id the server generated), and the collections' counts compared. An update or
delete of one document whose filter covers no unique index can match several: which one it changes is the plan's
choice, the hash cannot be kept, and it is never called proven (`sameness_not_shown`).

Documents and index keys examined decide, as on the engine's bench: explain's counts for a read, the server's counters
around the commands for a write (explain takes one write statement). Time in the session is shown, never deciding.
Round trips N -> chunks are counted, not timed.
"""

from __future__ import annotations

import copy
import json
import re
import time

MARK = re.compile(r"^«([^«»]*)»$")
OPTIONAL = "«optional»"
WRITES = ("update", "delete", "insert", "findAndModify")
READ_RULES = ("in_list", "group_first", "count_group")
COUNT_GROUP = {"_id": None, "n": {"$sum": 1}}



# --------------------------------------------------------------------------- the command

def _strip_optional(x, notes: list[str]):
    from .baseline_mongo import _strip_optional as strip
    return strip(x, notes)


def marks(x, path: str = "", out: list | None = None) -> list[tuple[str, str]]:
    """(name, field path) of every "«name»" value, the path as the harness reads it (operators skipped)."""
    out = [] if out is None else out
    if isinstance(x, str):
        m = MARK.match(x)
        if m:
            out.append((m.group(1), path))
    elif isinstance(x, list):
        for v in x:
            marks(v, path, out)
    elif isinstance(x, dict):
        for k, v in x.items():
            marks(v, path if k.startswith("$") or k == OPTIONAL else (f"{path}.{k}" if path else k), out)
    return out


def replace(x, values: dict):
    """The command with each "«name»" in `values` replaced (a deep copy)."""
    if isinstance(x, str):
        m = MARK.match(x)
        return copy.deepcopy(values[m.group(1)]) if m and m.group(1) in values else x
    if isinstance(x, list):
        return [replace(v, values) for v in x]
    if isinstance(x, dict):
        return {k: replace(v, values) for k, v in x.items()}
    return x


def equalities(f) -> dict[str, str]:
    """field -> mark name, for the top-level equalities of a filter on a run-time value (`{f: «x»}`, `{f: {$eq: «x»}}`)."""
    out = {}
    for k, v in (f or {}).items() if isinstance(f, dict) else []:
        if k.startswith("$") or k == OPTIONAL:
            continue
        if isinstance(v, dict) and set(v) == {"$eq"}:
            v = v["$eq"]
        m = MARK.match(v) if isinstance(v, str) else None
        if m:
            out[k] = m.group(1)
    return out


def eq_fields(f) -> set[str]:
    """Top-level fields a filter holds equal to one value (a literal or a run-time value)."""
    out = set()
    for k, v in (f or {}).items() if isinstance(f, dict) else []:
        if k.startswith("$") or k == OPTIONAL:
            continue
        if isinstance(v, dict):
            if set(v) == {"$eq"}:
                out.add(k)
        elif not isinstance(v, list):
            out.add(k)
    return out


def _table(inventory: dict | None, coll: str) -> dict | None:
    return next((t for t in (inventory or {}).get("tables") or [] if (t.get("name") or "").lower() == coll.lower()), None)


def is_array(table: dict | None, field: str) -> bool:
    """The schema holds `field` as an array (`tags[]`) or under one (`items[].sku`)."""
    for c in (table or {}).get("columns") or []:
        n = c.get("name") or ""
        if "[]" in n and n.replace("[]", "") == field:
            return True
    return False


def unique_over(table: dict | None, fields: set[str]) -> bool:
    """Some unique index (or _id) has every column among `fields`: the filter matches one document at most."""
    if "_id" in fields:
        return True
    for ix in (table or {}).get("indexes") or []:
        cols = [c.replace("[]", "") for c in ix.get("columns") or []]
        if ix.get("unique") and cols and not ix.get("where") and set(cols) <= fields:
            return True
    return False


# --------------------------------------------------------------------------- which values change per item

DECL = re.compile(r"\b(?:const|let|var)\s+(\{[^{}=]*\}|\[[^\[\]=]*\]|[A-Za-z_$][\w$]*)\s*(?::[^=;]+)?=\s*([^;\n]+)")
FN_HEAD = r"(?:^|[\s;])(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*{n}\s*(?:<[^>]*>)?\s*\(|(?:public\s+|private\s+|protected\s+|static\s+)*{n}\s*(?:<[^>]*>)?\s*\((?=[^)]*\)\s*(?::[^{{]+)?\{{)|{n}\s*[=:]\s*(?:async\s+)?(?:function\s*)?\()"


def _named(names) -> re.Pattern:
    """One of `names` read as a value: not a member after `.` (`o.name`), but a spread (`...name`) is."""
    return re.compile(r"(?<![\w$])(?:(?<=\.\.\.)|(?<!\.))(?:%s)(?![\w$])" % "|".join(re.escape(n) for n in sorted(names)))


def _names_in(pattern: str) -> set[str]:
    """Names a declaration binds: `x`, `{ a, b: c, ...rest }` -> {a, c, rest}, `[a, b]`."""
    p = pattern.strip()
    if p[:1] not in "{[":
        return {p}
    out = set()
    for part in p.strip("{}[]").split(","):
        part = part.split("=")[0].strip().lstrip(".").strip()
        if ":" in part:
            part = part.split(":")[1].strip()
        if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
            out.add(part)
    return out


def derived(body: str, names: set[str]) -> set[str]:
    """`names` and the names `body` declares from an expression that mentions one of them (to a fixpoint)."""
    out = set(names)
    for _ in range(6):
        grew = False
        rx = _named(out) if out else None
        for m in DECL.finditer(body):
            if rx is not None and rx.search(m.group(2)):
                new = _names_in(m.group(1)) - out
                if new:
                    out |= new
                    grew = True
        if not grew:
            break
    return out


def _args(text: str, at: int) -> list[str]:
    """A signature's parameters from its `(` at `at`, split at top-level commas (`Record<string, unknown>` is one)."""
    depth, cur, out = 0, [], []
    for i, ch in enumerate(text[at:], at):
        if ch in "([{" or (ch == "<" and depth >= 1):
            depth += 1
            if depth == 1:
                continue
        elif ch in ")]}" or (ch == ">" and depth > 1 and text[i - 1] != "="):
            depth -= 1
            if depth == 0:
                out.append("".join(cur).strip())
                return [a for a in out if a]
        if depth == 1 and ch == ",":
            out.append("".join(cur).strip())
            cur = []
        elif depth >= 1:
            cur.append(ch)
    return []


def _params(sig: str) -> list[set[str]]:
    """The names each parameter of a TypeScript / JavaScript signature binds, in order."""
    out = []
    for a in sig:
        a = re.sub(r"^\s*(?:public|private|protected|readonly)\s+", "", a).strip()
        head = a
        if a[:1] in "{[":
            depth = 0
            for i, ch in enumerate(a):
                depth += ch in "{[" or -(ch in "}]")
                if depth == 0:
                    head = a[:i + 1]
                    break
        else:
            head = re.split(r"[?:=]", a, 1)[0].lstrip(".").strip()
        out.append(_names_in(head))
    return out


def _function(src, rel: str, name: str) -> tuple[list[set[str]], str] | None:
    """(parameters, body) of the function or method `name` in file `rel`."""
    lines = src.lines(rel) or []
    rx = re.compile(FN_HEAD.format(n=re.escape(name)))
    for i, t in enumerate(lines):
        m = rx.search(t)
        if not m or re.match(r"\s*(?:return|await|if|for|while)\b", t):
            continue
        text = "\n".join(lines[i:i + 40])
        at = text.index("(", m.start() + (len(m.group(0)) - len(m.group(0).lstrip())))
        got = src.loop(rel, i + 1)
        return _params(_args(text, at)), (got[2] if got else "")
    return None


def item_names(root, lp: dict, member: dict) -> tuple[set[str] | None, str]:
    """(names that hold the loop's item where the member's command is written, how that was read). Hop 0: the loop's
    variables and the names its body derives from them. Hop 1: the parameters of the member's function the loop's call
    hands them to, and what its body derives from those; deeper, the same call by call along the loop's call path (up to
    loophoist's `max_depth`). None when the code cannot be read."""
    from .patterns import Source
    from . import loophoist as H
    vars_ = {v for v in lp.get("vars") or [] if v and v != "_"}
    hop = int(lp.get("hop") or 0)
    path = [str(x) for x in lp.get("path") or []]
    most = int(H.settings_of(None)["max_depth"])
    if root is None or not vars_:
        return None, "the loop's variable is not known"
    if hop > most or (hop and len(path) != hop + 1):
        return None, f"{hop} calls deep" if hop > most else "the loop's call path is not known"
    src = Source(root, 400)
    got = src.loop(lp.get("file") or "", int(lp.get("line") or 0))
    lines = src.lines(lp.get("file") or "") or []
    at = int(lp.get("line") or 0)
    if got:
        text = H._strip("\n".join(got[2].splitlines()[1:]))
    elif 1 <= at <= len(lines):     # `items.map((x) => f(x))`: an expression body, no braces to count
        text = H._strip("\n".join(lines[at - 1:at + 2]))
    else:
        return None, "the loop's text could not be read"
    names = derived(text, vars_)
    if hop == 0:
        return names, "the loop's variable and what its body derives from it"
    code = H.Code(root, H.settings_of(None))
    lang = H._lang(member.get("file") or "")
    for k in range(hop - 1, -1, -1):
        fn = code.find(path[k], lang, prefer=member.get("file") or "" if k == 0 else "")
        # its parameters read here: loophoist does not follow a destructured one, and splits `Record<string, unknown>`
        got = _function(src, fn["file"] if fn else (member.get("file") or "" if k == 0 else ""), path[k].split(".")[-1])
        if got is not None and got[1]:
            params, body = got
        elif fn is not None:
            params, body = [set(x) for x in fn["params"]], fn["text"]
        else:
            return None, f"the function {path[k]} could not be read"
        rx = _named(names)
        passed: set[str] = set()
        for args in H._calls(text, path[k]):
            for i, a in enumerate(args):
                if i < len(params) and rx.search(a):
                    passed |= params[i]
        if not passed:
            return None, f"no call to {path[k].split('.')[-1]} hands it the loop's item"
        text = H._strip(body)
        names = derived(text, passed)
    return names, ("the parameters the loop's call hands its item to" if hop == 1 else
                   f"the item followed through {hop} calls, argument to parameter")


def item_marks(cmd: dict, names: set[str] | None) -> set[str]:
    """Marks whose text names one of `names` (they change per item)."""
    if not names:
        return set()
    rx = _named(names)
    return {n for n, _ in marks(cmd) if rx.search(n)}


# --------------------------------------------------------------------------- reads: the batched form

def read_rule(cmd: dict, key: str, table: dict | None) -> tuple[dict | None, str]:
    """{rule, ...} for a read command whose filter field `key` takes the item, or (None, why)."""
    if "find" in cmd:
        f = cmd.get("filter") or {}
        if cmd.get("skip"):
            return None, "a skip per item has no batched form"
        lim = cmd.get("limit")
        if lim and int(lim) > 1:
            return None, "a limit over one per item has no batched form by rule"
        proj = cmd.get("projection") or {}
        if any(isinstance(v, dict) for v in proj.values()):
            return None, "a computed projection"
        if not lim or unique_over(table, eq_fields(f)):
            return {"rule": "in_list"}, ""
        if is_array(table, key):
            return None, "one document per item of an array field has no batched form by rule"
        return {"rule": "group_first"}, ""
    pipe = cmd.get("pipeline")
    if "aggregate" in cmd and isinstance(pipe, list) and len(pipe) == 2 and set(pipe[0]) == {"$match"} and pipe[1] == {"$group": COUNT_GROUP}:
        if any("[]." in (c.get("name") or "") and (c.get("name") or "").replace("[]", "") == key for c in (table or {}).get("columns") or []):
            return None, "a count per item of a field inside an array of documents"
        return {"rule": "count_group", "unwind": is_array(table, key)}, ""
    return None, "no rule batches this command (a find with one field equal to the item, or a count, is what rules batch)"


def _filter_of(cmd: dict) -> dict:
    if "find" in cmd:
        return cmd.get("filter") or {}
    return ((cmd.get("pipeline") or [{}])[0] or {}).get("$match") or {}


def batched_read(cmd: dict, rule: dict, key: str, items: list) -> dict:
    """The one command for `items` (values as the harness gives them)."""
    f = copy.deepcopy(_filter_of(cmd))
    f[key] = {"$in": list(items)}
    if rule["rule"] == "in_list":
        out = {k: copy.deepcopy(v) for k, v in cmd.items() if k != "limit"}
        out["filter"] = f
        proj = out.get("projection")
        if rule.get("add_key") and proj:
            out["projection"] = {**proj, key: 1} if rule["add_key"] == "include" else {k: v for k, v in proj.items() if k != key}
        return out
    if rule["rule"] == "group_first":
        pipe: list[dict] = [{"$match": f}]
        if cmd.get("sort"):
            pipe.append({"$sort": copy.deepcopy(cmd["sort"])})
        pipe.append({"$group": {"_id": f"${key}", "codecop_d": {"$first": "$$ROOT"}}})
        proj = cmd.get("projection") or {}
        if proj:
            inc = any(v for k, v in proj.items() if k != "_id")
            p = {f"codecop_d.{k}": v for k, v in proj.items() if k != "_id" or not inc}
            if inc and proj.get("_id", 1):
                p["codecop_d._id"] = 1
            pipe.append({"$project": p})
        return {"aggregate": cmd["find"], "pipeline": pipe, "cursor": {}}
    pipe = [{"$match": f}]
    if rule.get("unwind"):      # a document counts once per item it holds, however often the array repeats it
        pipe += [{"$unwind": f"${key}"}, {"$match": {key: {"$in": list(items)}}}, {"$group": {"_id": {"k": f"${key}", "d": "$_id"}}},
                 {"$group": {"_id": "$_id.k", "n": {"$sum": 1}}}]
    else:
        pipe.append({"$group": {"_id": f"${key}", "n": {"$sum": 1}}})
    return {"aggregate": cmd["aggregate"], "pipeline": pipe, "cursor": {}}


def _key_rule(cmd: dict, rule: dict, key: str) -> dict:
    """A find's projection that leaves out the key field gets it (the batch tells items apart by it); said, and stripped
    again before the documents are compared."""
    proj = cmd.get("projection") or {}
    if rule["rule"] != "in_list" or not proj or key == "_id":
        return rule
    inc = any(v for k, v in proj.items() if k != "_id")
    if inc and not proj.get(key):
        return {**rule, "add_key": "include"}
    if not inc and key in proj:
        return {**rule, "add_key": "exclude"}
    return rule


def describe_read(cmd: dict, rule: dict, key: str, model: str) -> str:
    """The batched read as the developer writes it (Mongoose), the items as `ids`."""
    f = {**{k: v for k, v in _filter_of(cmd).items()}, key: {"$in": "«ids»"}}
    js = json.dumps(f, ensure_ascii=False).replace('"«ids»"', "ids")
    if rule["rule"] == "in_list":
        proj = batched_read(cmd, rule, key, []).get("projection")
        extra = (f".sort({json.dumps(cmd['sort'])})" if cmd.get("sort") else "") + (f".select({json.dumps(proj)})" if proj else "")
        return f"{model}.find({js}){extra}  // then each item's documents by their {key}"
    if rule["rule"] == "group_first":
        sort = f"{{ $sort: {json.dumps(cmd['sort'])} }}, " if cmd.get("sort") else ""
        return f'{model}.aggregate([{{ $match: {js} }}, {sort}{{ $group: {{ _id: "${key}", first: {{ $first: "$$ROOT" }} }} }}])'
    if rule.get("unwind"):
        return (f'{model}.aggregate([{{ $match: {js} }}, {{ $unwind: "${key}" }}, {{ $match: {{ {key}: {{ $in: ids }} }} }}, '
                f'{{ $group: {{ _id: {{ k: "${key}", d: "$_id" }} }} }}, {{ $group: {{ _id: "$_id.k", n: {{ $sum: 1 }} }} }}])  // an id with no group counts 0')
    return f'{model}.aggregate([{{ $match: {js} }}, {{ $group: {{ _id: "${key}", n: {{ $sum: 1 }} }} }}])  // an id with no group counts 0'


def find_key(cmd: dict, names: set[str] | None, why_names: str) -> tuple[str | None, str]:
    """(field, basis) of the filter that takes the item, or (None, why)."""
    f = _filter_of(cmd)
    eqs = equalities(f)
    all_marks = marks(f)
    if not eqs:
        return None, "no equality on a run-time value"
    if len(eqs) == 1 and len({n for n, _ in all_marks}) == 1:
        return next(iter(eqs)), "the filter's only run-time value, and the loop's item reaches the command"
    if names is None:
        return None, f"{len(eqs)} equalities could take the item ({why_names})"
    item = item_marks({"f": f}, names)
    hit = [k for k, n in eqs.items() if n in item]
    other = {n for n, _ in all_marks if n in item} - {eqs[k] for k in hit}
    if len(hit) > 1:
        return None, "the item reaches more than one filter (a composite key)"
    if other:
        return None, "the item reaches a filter that is not an equality"
    if len(hit) == 1:
        return hit[0], f"the filter whose value names the loop's item ({why_names})"
    return None, f"no filter's value names the loop's item ({why_names})"


# --------------------------------------------------------------------------- planning

def _model(site: dict | None, table: dict | None, coll: str) -> str:
    return (table or {}).get("model") or ((site or {}).get("orm") or {}).get("model") or coll


def prepare_read(plan: dict, p: dict, m: dict, cand: dict | None, site: dict | None, lp: dict, root, inventory: dict | None) -> dict:
    """The plan of a read member on MongoDB: its key, the batched command by rule, or a skip with the existing reasons."""
    from .loopbench import engine_reason
    plan["mongo_loop"] = True
    why_engine = engine_reason((site or {}).get("engine") or m.get("engine") or "", "mongodb")
    if why_engine:
        plan["skip"] = why_engine
        return plan
    if cand is None or not cand.get("baseline_sql"):
        plan["skip"] = "loop_member_not_runnable"
        plan["why"] = "no runnable command stands for the call (its text has a run-time part, or its collection has no schema)"
        return plan
    cmd = json.loads(cand["baseline_sql"])
    mlp = next((x for x in (site or {}).get("loop_context") or [] if (x.get("file"), int(x.get("line") or 0)) == (lp.get("file"), int(lp.get("line") or 0))),
               {**lp, "hop": m.get("hop", 0)})
    names, why_names = item_names(root, mlp, m)
    key, basis = find_key(cmd, names, why_names)
    plan.update(finding=cand["finding"], cand=cand, key_basis=basis)
    if key is None:
        plan["skip"] = "loop_key_not_found"
        return plan
    coll = cand["tables"][0]
    table = _table(inventory, coll)
    rule, why = read_rule(cmd, key, table)
    if rule is None:
        plan["skip"], plan["no_rule"] = "loop_variants_not_asked", why
        return plan
    rule = _key_rule(cmd, rule, key)
    if rule.get("add_key") and "." in key:
        plan["skip"], plan["no_rule"] = "loop_variants_not_asked", "the projection leaves out the nested field that takes the item"
        return plan
    plan["key"] = {"param": equalities(_filter_of(cmd))[key], "column": key, "type": "", "expr": key}
    plan["mongo"] = {"command": cmd, "rule": rule, "key": key, "array": is_array(table, key), "collection": coll}
    plan["variants"] = [{"rule": rule["rule"], "source": "mechanical", "sql": json.dumps(batched_read(cmd, rule, key, ["«ids»"]), sort_keys=True),
                         "change": describe_read(cmd, rule, key, _model(site, table, coll))}]
    return plan


def op_of(cmd: dict) -> str | None:
    """The write command's name: its first of WRITES whose value is the collection (a findAndModify also has `update`)."""
    return next((k for k in WRITES if isinstance(cmd.get(k), str)), None) if isinstance(cmd, dict) else None


def write_rule(cmd: dict) -> tuple[dict | None, str]:
    op = op_of(cmd)
    if op is None:
        return None, "not a write command"
    if op == "findAndModify":
        if cmd.get("sort"):
            return None, "a findOneAndUpdate with a sort has no batched form by rule"
        return {"rule": "bulk_write", "op": op}, ""
    stmts = cmd.get({"update": "updates", "delete": "deletes", "insert": "documents"}[op])
    if not isinstance(stmts, list) or len(stmts) != 1:
        return None, "the command is not one statement per call"
    return {"rule": "bulk_write", "op": op}, ""


def statements_of(cmd: dict) -> list:
    """The command's statements in the form a batched command holds them."""
    op = op_of(cmd)
    if op == "findAndModify":
        if cmd.get("remove"):
            return [{"q": cmd.get("query") or {}, "limit": 1}]
        return [{"q": cmd.get("query") or {}, "u": cmd.get("update") or {}, "upsert": bool(cmd.get("upsert")), "multi": False}]
    return list(cmd[{"update": "updates", "delete": "deletes", "insert": "documents"}[op]])


def parts(cmd: dict) -> tuple:
    """(filter, update, document) of a write command's one statement; None where it has none."""
    s = statements_of(cmd)[0]
    op = op_of(cmd)
    if op == "insert":
        return None, None, s
    if op == "delete" or cmd.get("remove"):
        return s.get("q"), None, None
    return s.get("q"), s.get("u"), None


def batched_write(cmds: list[dict], chunk: int) -> list[dict]:
    """The per-item commands as `ceil(N / chunk)` commands of their statements, unordered (bulkWrite / insertMany)."""
    first = cmds[0]
    op = op_of(first)
    coll = first[op]
    if op == "findAndModify":
        op = "delete" if first.get("remove") else "update"
    field = {"update": "updates", "delete": "deletes", "insert": "documents"}[op]
    stmts = [s for c in cmds for s in statements_of(c)]
    return [{op: coll, field: stmts[i:i + chunk], "ordered": False} for i in range(0, len(stmts), max(chunk, 1))]


def describe_write(cmd: dict, model: str) -> str:
    if op_of(cmd) == "insert":
        return f"{model}.insertMany(docs, {{ ordered: false }})  // one command for the loop's documents"
    if op_of(cmd) == "delete" or cmd.get("remove"):
        s = statements_of(cmd)[0]
        op = "deleteOne" if s.get("limit") == 1 else "deleteMany"
        return f"{model}.bulkWrite(items.map((x) => ({{ {op}: {{ filter: {json.dumps(s.get('q'), ensure_ascii=False)} }} }})), {{ ordered: false }})"
    s = statements_of(cmd)[0]
    op = "updateMany" if s.get("multi") else "updateOne"
    up = ", upsert: true" if s.get("upsert") else ""
    return (f"{model}.bulkWrite(items.map((x) => ({{ {op}: {{ filter: {json.dumps(s.get('q'), ensure_ascii=False)}, update: {json.dumps(s.get('u'), ensure_ascii=False)}{up} }} }})), "
            "{ ordered: false })")


OTHER_WORK = re.compile(r"\bfetch\s*\(|\baxios(?:\.\w+)?\s*(?:<[^>]*>)?\(|\bhttps?\.(?:get|request)\s*\(|\bgot(?:\.\w+)?\s*\(|\bundici\b|"
                        r"\bsuperagent\b|\bnew\s+WebSocket\b|\bfs\.(?:promises\.)?\w+\s*\(|\bfsp?\.\w+(?:Sync)?\s*\(|\bexecSync\s*\(|\bspawn\s*\(")


def network_in_loop(root, lp: dict, inventory: dict | None) -> bool:
    """The loop does network or file work between its writes: in its body, or in a function on the way from it to any
    statement discover linked to it. A batch written after such a loop leaves another state when that work fails half way:
    never a win (MONGODB.md 3.2)."""
    from .patterns import Source
    from . import loophoist as H
    if root is None:
        return False
    got = Source(root, 400).loop(lp.get("file") or "", int(lp.get("line") or 0))
    if got and OTHER_WORK.search(H._strip(got[2])):
        return True
    code = H.Code(root, H.settings_of(None))
    fns = set()
    for s in (inventory or {}).get("call_sites") or []:
        for x in s.get("loop_context") or []:
            if (x.get("file"), int(x.get("line") or 0)) == (lp.get("file"), int(lp.get("line") or 0)):
                fns |= {(str(f), s.get("file") or "") for f in (x.get("path") or [])[:-1]}
    for f, rel in sorted(fns):
        fn = code.find(f, H._lang(rel), prefer=rel)
        if fn is not None and OTHER_WORK.search(H._strip(fn["text"])):
            return True
    return False


def returned_unused(root, lp: dict, member: dict) -> bool:
    """A findOneAndUpdate's document is dropped: the call is a statement of its own (`await X.findOneAndUpdate(..)`), or
    (one call down) every call the loop's body makes to the function that returns it is."""
    from .patterns import Source
    src = Source(root, 400) if root else None
    hop = int(lp.get("hop") or 0)
    if src is None or hop > 1:
        return False
    if hop == 0:
        ls = src.lines(member.get("file") or "") or []
        at = int(member.get("line") or 0)
        return 1 <= at <= len(ls) and re.match(r"\s*await\s+[\w$.]+\s*\(", ls[at - 1]) is not None
    path = [str(x) for x in lp.get("path") or []]
    got = src.loop(lp.get("file") or "", int(lp.get("line") or 0))
    if not got or len(path) != 2:
        return False
    name = re.escape(path[0].split(".")[-1])
    lines = [t for t in got[2].splitlines() if re.search(r"(?<![\w$])%s\s*\(" % name, t)]
    return bool(lines) and all(re.match(r"\s*(?:await\s+)?[\w$.]*(?<![\w$])%s\s*\(" % name, t) for t in lines)


def object_literal(text: str):
    """A plain JavaScript object literal as a command part: string, number, true/false/null literals kept, any other value
    the run-time value "«its text»"; None for a spread, a computed key or anything else."""
    from .loophoist import _args_of
    t = text.strip()
    if not (t.startswith("{") and t.endswith("}")):
        return None
    out = {}
    for e in _args_of("(" + t[1:-1] + ")", 0) or []:
        m = re.fullmatch(r"""\s*(?:([A-Za-z_$][\w$]*)|'([^']*)'|"([^"]*)")\s*(?::\s*(.+))?""", e, re.S)
        if not m or e.lstrip().startswith("..."):
            return None
        key = m.group(1) or m.group(2) or m.group(3)
        v = (m.group(4) if m.group(4) is not None else key).strip()
        if re.fullmatch(r"'[^'\\]*'|\"[^\"\\]*\"", v):
            out[key] = v[1:-1]
        elif re.fullmatch(r"-?\d+(?:\.\d+)?", v):
            out[key] = float(v) if "." in v else int(v)
        elif v in ("true", "false", "null"):
            out[key] = {"true": True, "false": False, "null": None}[v]
        elif v.startswith(("{", "[")) or "`" in v:
            return None
        else:
            out[key] = f"«{v}»"
    return out


def passed_object(root, lp: dict, member: dict, name: str):
    """The object the loop's own call passes for the member function's parameter `name` (one call down): an object
    literal at the call, or a `const` the loop's body binds to one. None when it is anything else."""
    from .patterns import Source
    from . import loophoist as H
    path = [str(x) for x in lp.get("path") or []]
    if root is None or int(lp.get("hop") or 0) != 1 or len(path) != 2:
        return None
    src = Source(root, 400)
    got = src.loop(lp.get("file") or "", int(lp.get("line") or 0))
    fn = H.Code(root, H.settings_of(None)).find(path[0], H._lang(member.get("file") or ""), prefer=member.get("file") or "")
    if not got or fn is None:
        return None
    mine = _function(src, fn["file"], path[0].split(".")[-1])
    at = next((i for i, ps in enumerate(mine[0] if mine else fn["params"]) if name in ps), None)
    body = got[2]
    found = []
    for args in H._calls(body, path[0]):
        if at is None or at >= len(args):
            return None
        a = args[at].strip()
        if re.fullmatch(r"[A-Za-z_$][\w$]*", a):
            d = re.search(r"\b(?:const|let|var)\s+%s\s*=\s*\{" % re.escape(a), body)
            if not d:
                return None
            start = d.end() - 1
            depth = 0
            for j in range(start, len(body)):
                depth += {"{": 1, "}": -1}.get(body[j], 0)
                if depth == 0:
                    a = body[start:j + 1]
                    break
        found.append(object_literal(a))
    return found[0] if found and all(f is not None and f == found[0] for f in found) else None


def with_filter(cmd: dict, f: dict) -> dict:
    out = copy.deepcopy(cmd)
    if op_of(out) == "findAndModify":
        out["query"] = f
    else:
        out[{"update": "updates", "delete": "deletes"}[op_of(out)]][0]["q"] = f
    return out


def prepare_write(plan: dict, p: dict, m: dict, site: dict | None, root, inventory: dict | None) -> dict:
    """The plan of a write member on MongoDB: the same statements in one command, or a skip with the existing reasons."""
    from .loopbench import RUNTIME_TEXT
    from . import loopwrites
    plan["mongo_loop"] = True
    try:
        cmd = json.loads((site or {}).get("sql") or "")
    except ValueError:
        cmd = None
    if not isinstance(cmd, dict):
        plan["skip"] = "loop_member_not_runnable"
        plan["why"] = "no command text at the call"
        return plan
    notes: list[str] = []
    cmd = _strip_optional(cmd, notes)
    op = op_of(cmd)
    coll = cmd.get(op) if op else None
    if not isinstance(coll, str) or MARK.match(coll):
        plan["skip"], plan["why"] = RUNTIME_TEXT, "the collection is known only at run time"
        return plan
    table = _table(inventory, coll)
    if table is None:
        plan["skip"] = "loop_member_not_runnable"
        plan["why"] = f"no schema of {coll} in the repository"
        return plan
    rule, why = write_rule(cmd)
    if rule is None:
        plan["skip"], plan["no_rule"] = "write_loop_no_rule", why
        return plan
    lp = (p.get("loops") or [{}])[0]
    mlp = next((x for x in (site or {}).get("loop_context") or [] if (x.get("file"), int(x.get("line") or 0)) == (lp.get("file"), int(lp.get("line") or 0))),
               {**lp, "hop": m.get("hop", 0)})
    q, u, _ = parts(cmd)
    from_call: set[str] = set()
    if isinstance(q, str) and MARK.match(q):
        got = passed_object(root, mlp, m, MARK.match(q).group(1))
        if got is not None:
            cmd, q = with_filter(cmd, got), got
            notes.append("the filter as the loop's call writes it (its own parameter at the command)")
            # its values are written in the loop's body: the item's names there say which change per item
            from_call = item_marks(got, item_names(root, {**mlp, "hop": 0, "path": None}, m)[0])
    if isinstance(q, str) or isinstance(u, str):
        plan["skip"], plan["why"] = RUNTIME_TEXT, (f"the {'filter' if isinstance(q, str) else 'update'} is one value the code passes "
                                                   "whole (its fields are not in the command)")
        return plan
    names, why_names = item_names(root, mlp, m)
    per_item = item_marks(cmd, names) | from_call
    all_marks = {n for n, _ in marks(cmd)}
    if not per_item and len(all_marks) == 1:
        per_item = set(all_marks)
    if not per_item and all_marks:
        plan["skip"], plan["key_basis"] = "loop_key_not_found", f"no value of the write names the loop's item ({why_names})"
        return plan
    stmt = statements_of(cmd)[0]
    multi = isinstance(stmt, dict) and (stmt.get("multi") is True or ("limit" in stmt and stmt.get("limit") == 0))
    one_of_many = op != "insert" and not multi and not unique_over(table, eq_fields(q))
    cand = {"finding": None, "tables": [coll], "write": {"target": coll, "returning": op == "findAndModify"}}
    uniques = sorted({(ix.get("columns") or [""])[-1].replace("[]", "") for ix in table.get("indexes") or [] if ix.get("unique")} - {"_id", ""})
    plan.update(cand=cand, rule=rule, mongo={"command": cmd, "op": op, "collection": coll, "per_item": sorted(per_item),
                                             "one_of_many": one_of_many, "unique_fields": uniques, "notes": notes, "key_basis": why_names})
    plan["variants"] = [{"rule": rule["rule"], "source": "mechanical", "sql": json.dumps(batched_write([cmd], 1000)[0], sort_keys=True),
                         "change": describe_write(cmd, _model(site, table, coll))}]
    plan["tradeoffs"] = loopwrites.tradeoffs(p, cand, root, inventory, site) + (["network_work_in_loop"] if network_in_loop(root, lp, inventory) else [])
    if "returning_per_row" in plan["tradeoffs"] and returned_unused(root, mlp, m):
        plan["tradeoffs"].remove("returning_per_row")
    return plan


# --------------------------------------------------------------------------- values from the sandbox

def _docs(sb, cmd: dict) -> list[dict]:
    got = sb.command(cmd)
    return list(((got.get("cursor") or {}).get("firstBatch")) or [])


def get_path(doc, path: str):
    """The value at a dotted path; through an array, its first element's (as the harness binds)."""
    o = doc
    for part in path.split("."):
        if isinstance(o, list):
            o = o[0] if o else None
        if not isinstance(o, dict) or part not in o:
            return None
        o = o[part]
    return o


def _without(f, drop: set[str]):
    """A filter with its parts on run-time values `drop` left out (top level and inside operators)."""
    if isinstance(f, dict):
        out = {}
        for k, v in f.items():
            if isinstance(v, str) and MARK.match(v) and MARK.match(v).group(1) in drop:
                continue
            w = _without(v, drop)
            if isinstance(v, dict) and v and not w:
                continue
            out[k] = w
        return out
    if isinstance(f, list):
        return [_without(v, drop) for v in f if not (isinstance(v, str) and MARK.match(v) and MARK.match(v).group(1) in drop)]
    return f


def anchor(sb, coll: str, f: dict, fixed: set[str]) -> tuple[dict | None, dict]:
    """(a document, the values of the `fixed` marks bound from it): the heaviest combination of the filter's equalities on
    those marks first, as the SQL bench takes the value most rows hold."""
    if not fixed:
        return None, {}
    lit = _without(f, fixed | {n for n, _ in marks(f)})
    eq = {k: n for k, n in equalities(f).items() if n in fixed}
    match = dict(lit)
    if eq:
        top = _docs(sb, {"aggregate": coll, "pipeline": [{"$match": lit}, {"$group": {"_id": {k.replace(".", "․"): f"${k}" for k in eq}, "n": {"$sum": 1}}},
                                                          {"$sort": {"n": -1, "_id": 1}}, {"$limit": 1}], "cursor": {}})
        if top:
            match.update({k: top[0]["_id"].get(k.replace(".", "․")) for k in eq})
    got = _docs(sb, {"find": coll, "filter": match, "sort": {"_id": 1}, "limit": 1})
    if not got:
        got = _docs(sb, {"find": coll, "filter": {}, "sort": {"_id": 1}, "limit": 1})
    if not got:
        return None, {}
    doc = got[0]
    paths = dict(marks(f))
    vals = {}
    for name in fixed:
        v = get_path(doc, paths.get(name) or "")
        if v is not None:
            vals[name] = v
    return doc, vals


def absent_values(present: list, n: int) -> list:
    """`n` values like `present`'s that no document holds (none for dates and flags)."""
    if not present or n <= 0:
        return []
    v = present[0]
    if isinstance(v, dict) and "$oid" in v:
        return [{"$oid": f"ffffffffffffffff{i:08x}"} for i in range(1, n + 1)]
    if isinstance(v, bool) or isinstance(v, dict):
        return []
    if isinstance(v, (int, float)):
        top = max(x for x in present if isinstance(x, (int, float)) and not isinstance(x, bool))
        return [int(top) + 1_000_003 + i for i in range(n)]
    return [f"codecop-absent-{i}" for i in range(1, n + 1)]


def _canon(x) -> str:
    return json.dumps(x, sort_keys=True, separators=(",", ":"))


def read_items(sb, plan: dict, n: int, cfg: dict, fixed_vals: dict) -> tuple[list, dict]:
    """N items: key values the collection holds under the filter's other conditions, a share that holds none, one twice."""
    mg = plan["mongo"]
    cmd, key, coll = mg["command"], mg["key"], mg["collection"]
    f = replace(_without(_filter_of(cmd), {plan["key"]["param"]}), fixed_vals)
    f = {k: v for k, v in f.items() if k != key}
    absent_n = max(1, int(round(n * cfg["absent_share"]))) if n >= 2 else 0
    dup = min(int(cfg["duplicate_items"]), max(n - 1, 0))
    want = max(n - absent_n - dup, 1)
    pipe = [{"$match": f}] + ([{"$unwind": f"${key}"}] if mg.get("array") else []) + \
        [{"$group": {"_id": f"${key}"}}, {"$match": {"_id": {"$ne": None}}}, {"$sort": {"_id": 1}}, {"$limit": want}]
    items = [d["_id"] for d in _docs(sb, {"aggregate": coll, "pipeline": pipe, "cursor": {"batchSize": want + 1}})]
    present = len(items)
    items += absent_values(items, absent_n)
    items += items[:dup] if present else []
    return items, {"present": present, "absent": len(items) - present - (min(dup, present) if present else 0), "repeated": min(dup, present)}


def _values_at(doc, path: str) -> list[str]:
    v = get_path(doc, path) if "." in path else (doc or {}).get(path)
    if isinstance(v, list):
        return [_canon(x) for x in v] + [_canon(v)]
    return [_canon(v)]


def _strip(doc: dict, key: str) -> dict:
    return {k: v for k, v in doc.items() if k != key}


def compare(plan: dict, items: list, per: list[list[dict]], batch: list[dict]) -> tuple[int, int, str]:
    """(items compared, items that differ, the first difference) of the batch's documents against each item's own."""
    mg = plan["mongo"]
    rule, key = mg["rule"], mg["key"]
    differ, first = 0, ""
    if rule["rule"] == "count_group":
        counts = {_canon(d.get("_id")): int(d.get("n") or 0) for d in batch}
        for item, docs in zip(items, per):
            mine = int((docs[0] if docs else {}).get("n") or 0)
            if counts.get(_canon(item), 0) != mine:
                differ += 1
                first = first or f"item {_canon(item)[:80]}: {mine} by itself, {counts.get(_canon(item), 0)} in the batch"
        return len(items), differ, first
    if rule["rule"] == "group_first":
        by = {_canon(d.get("_id")): [d.get("codecop_d")] for d in batch}
    else:
        by = {}
        for d in batch:
            for v in set(_values_at(d, key)):
                by.setdefault(v, []).append(_strip(d, key) if rule.get("add_key") else d)
    # a findOne with no sort returns any one matching document: the same number per item is the same result (the SQL rule
    # for a LIMIT with no ORDER BY, loopbench.compare_item)
    any_one = rule["rule"] == "group_first" and not mg["command"].get("sort")
    for item, docs in zip(items, per):
        got = sorted(_canon(d) for d in by.get(_canon(item), []))
        mine = sorted(_canon(d) for d in docs)
        if (len(got) != len(mine)) if any_one else (got != mine):
            differ += 1
            first = first or f"item {_canon(item)[:80]}: {len(mine)} document(s) by itself, {len(got)} in the batch"
    return len(items), differ, first


# --------------------------------------------------------------------------- running

def _seq(sb, cmds: list[dict], explain: bool) -> dict:
    return sb.ask({"op": "seq", "cmds": cmds, "explain": explain}, timeout=sb.statement_timeout_s * max(len(cmds), 1))


def _m(got: dict | None, statements: int, error: str = "") -> dict:
    if not got:
        return {"ok": False, "error": error[:300], "read_rows": 0, "keys_examined": 0, "read_bytes": 0}
    rows = sum(len(r) for r in got.get("results") or [] if isinstance(r, list))
    return {"ok": True, "read_rows": int(got.get("docs_examined") or 0) + int(got.get("keys_examined") or 0), "read_bytes": 0,
            "docs_examined": int(got.get("docs_examined") or 0), "keys_examined": int(got.get("keys_examined") or 0),
            "result_rows": rows, "duration_ms": float(got.get("ms") or 0), "statements": statements}


def run_read(sb, plan: dict, cfg: dict, log=lambda msg: None, tables: list[dict] | None = None) -> dict:
    """The member's N commands against the batched one(s), on the typical and the heavy run (loopbench's shape)."""
    from .engines.base import QueryError
    from .loopbench import _n_of, _run_verdict, _combined, reads_change
    from .engines.base import Measurement
    started = time.monotonic()
    out = {"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"], "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (plan["cand"].get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    mg = plan["mongo"]
    cmd, key, rule = mg["command"], mg["key"], mg["rule"]
    kp = plan["key"]["param"]
    fixed = {n for n, _ in marks(cmd)} - {kp}
    try:
        _, fixed_vals = anchor(sb, mg["collection"], _filter_of(cmd), fixed)
    except QueryError as e:
        out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
        return out
    if fixed - set(fixed_vals):
        from .blockers import runtime_detail
        out["skip"], out["why"] = "statement_known_at_run_time", runtime_detail(sorted(fixed - set(fixed_vals)))
        return out
    n, basis = _n_of(plan, cfg, None)
    heavy_n = min(max(int(round(n * cfg["heavy_factor"])), n), int(cfg["max_items"]))
    out["items_basis"] = basis
    chunk = max(int(cfg["chunk_size"]), 1)
    rec = {"index": 0, "rule": rule["rule"], "source": "mechanical"}
    said = {}
    for which, count in (("typical", n), ("heavy", heavy_n)):
        try:
            items, how = read_items(sb, plan, count, cfg, fixed_vals)
        except QueryError as e:
            out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
            return out
        per_cmds = [replace(cmd, {**fixed_vals, kp: it}) for it in items]
        try:
            base = _seq(sb, per_cmds, True)
            base_m = _m(base, len(per_cmds))
        except QueryError as e:
            base, base_m = None, _m(None, len(per_cmds), str(e))
        out["runs"][which] = {"items": len(items), **how, "statements": len(items), "baseline": base_m}
        if not base_m["ok"]:
            rec[which] = {"measurement": {"ok": False, "error": base_m.get("error", "")}, "all_match": None}
            said[which] = ("failed", base_m.get("error", ""))
            continue
        uniq = list({_canon(i): i for i in items}.values())
        b_cmds = [replace(batched_read(cmd, rule, key, uniq[i:i + chunk]), fixed_vals) for i in range(0, len(uniq), chunk)]
        got: dict = {"statements": len(b_cmds)}
        try:
            after = _seq(sb, b_cmds, True)
            var_d = _m(after, len(b_cmds))
        except QueryError as e:
            after, var_d = None, _m(None, len(b_cmds), str(e))
        got["measurement"] = var_d
        if var_d["ok"]:
            per_docs = base.get("results") or []
            batch_docs = [d for r in after.get("results") or [] for d in r]
            if sum(len(r) for r in per_docs) + len(batch_docs) > int(cfg["max_compare_rows"]):
                got["all_match"], got["why"] = None, "more documents than [loops] max_compare_rows"
            else:
                compared, differ, first = compare(plan, items, per_docs, batch_docs)
                got.update(items_compared=compared, items_differ=differ, all_match=differ == 0)
                if first:
                    got["first_difference"] = first
                if differ == 0 and base_m.get("result_rows", 0) == 0:
                    got["all_match"], got["why"] = None, "no item selected a row"
            bm = Measurement(ok=True, read_rows=base_m["read_rows"])
            vm = Measurement(ok=True, read_rows=var_d["read_rows"])
            got["reads"] = reads_change(bm, vm, False, 0, int(getattr(sb, "floor_rows", 0)))
            got["examined"] = {"before": base_m["read_rows"], "after": var_d["read_rows"]}
            vm_err = vm
        else:
            vm_err = Measurement(ok=False, error=var_d.get("error", ""))
        got["statements_before"], got["statements_after"] = len(items), len(b_cmds)
        rec[which] = got
        said[which] = _run_verdict(got, vm_err)
    rec["verdict"], rec["reason"] = _combined(said)
    out["variants"].append(rec)
    log(f"loop {plan['id']} ({plan.get('symbol') or plan['site_id']}) {rule['rule']}: {rec['verdict']}: {rec['reason'][:160]}")
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _pool(sb, coll: str, f: dict, n: int) -> list[dict]:
    """Up to `n` documents under the filter (bound), else of the whole collection."""
    got = _docs(sb, {"find": coll, "filter": f, "sort": {"_id": 1}, "limit": n, "batchSize": n})
    if len(got) < 2:
        got = _docs(sb, {"find": coll, "filter": {}, "sort": {"_id": 1}, "limit": n, "batchSize": n})
    return got


def _whole(doc: dict, leave: set[str]) -> dict:
    return {k: v for k, v in (doc or {}).items() if k != "_id" and k not in leave}


def write_items(sb, plan: dict, n: int, cfg: dict) -> list[dict] | None:
    """N value sets (mark name -> value): the filter's per-item values from one document, the update's from the next, a
    quarter of the filters with a value no document holds; the values that do not change per item from one anchor."""
    mg = plan["mongo"]
    cmd, coll, per = mg["command"], mg["collection"], set(mg["per_item"])
    q, u, doc = parts(cmd)
    q = q if isinstance(q, dict) else {}
    qm, um, dm = marks(q), marks(u), marks(doc)
    fixed = {nm for nm, _ in qm + um + dm} - per
    _, fixed_vals = anchor(sb, coll, q, fixed & {nm for nm, _ in qm})
    pool = _pool(sb, coll, replace(_without(q, per), fixed_vals), n + 1)
    if not pool:
        return None
    for nm, path in um + dm:
        if nm in fixed and nm not in fixed_vals and path and get_path(pool[0], path) is not None:
            fixed_vals[nm] = get_path(pool[0], path)
    # a whole object under an update operator ($set: changes) takes a document's fields but those the filter or another
    # operator of the same update sets (the server refuses a path set twice)
    elsewhere = {path for _, path in qm} | {k for v in (u or {}).values() if isinstance(v, dict) for k in v}
    key_marks = [nm for nm, _ in qm if nm in per]
    out = []
    for i in range(n):
        d, e = pool[i % len(pool)], pool[(i + 1) % len(pool)]
        vals = dict(fixed_vals)
        for nm, path in qm:
            if nm in per and nm not in vals:
                v = get_path(d, path)
                if v is None or (i % 4 == 3 and nm == key_marks[-1]):
                    got = absent_values([v if v is not None else ""], i + 1)
                    v = got[-1] if got else v
                vals[nm] = v
        for nm, path in um:
            if nm in per and nm not in vals:
                v = (get_path(e, path) if get_path(e, path) is not None else get_path(d, path)) if path else _whole(e, elsewhere)
                if v is None:
                    return None
                vals[nm] = v
        for nm, path in dm:
            if nm in per and nm not in vals:
                v = get_path(e, path) if path else _whole(e, set())
                if v is None:
                    return None
                if isinstance(v, dict) and not path:
                    # a copied document keeps no unique value of another: each unique index's last field made new
                    for f in mg.get("unique_fields") or []:
                        if f in v:
                            got = absent_values([v[f]], i + 1)
                            v[f] = got[-1] if got else v[f]
                vals[nm] = v
        out.append(vals)
    if out and int(cfg.get("duplicate_items", 1)):
        out.append(dict(out[0]))
    return out


def _side(sb, coll: str, cmds: list[dict], target: dict, omit: list[str]) -> dict:
    """One side on a fresh scratch copy: examined, time, and the targeted documents' hash afterwards."""
    to = sb.ask({"op": "copy", "coll": coll})["name"]
    try:
        run = sb.ask({"op": "seq", "cmds": [retarget(c, to) for c in cmds], "explain": False},
                     timeout=sb.statement_timeout_s * max(len(cmds), 1))
        h = sb.ask({"op": "hash_where", "coll": to, "filter": target, "omit": omit})
    finally:
        try:
            sb.command({"drop": to})
        except Exception:       # noqa: BLE001 -- a scratch copy left behind is dropped with the sandbox
            pass
    errors = sum(int(r.get("errors") or 0) for r in run.get("results") or [])
    return {"docs_examined": int(run.get("docs_examined") or 0), "keys_examined": int(run.get("keys_examined") or 0),
            "time_ms": float(run.get("ms") or 0), "hash": h.get("hash"), "targeted": int(h.get("n") or 0), "total": int(h.get("total") or 0),
            "write_errors": errors, "first_error": next((r.get("first_error") for r in run.get("results") or [] if r.get("first_error")), "")}


ONE_OF_MANY = ("the filter covers no unique index: which matching document each statement changes is the plan's choice, so the "
               "final state cannot be held to")


def write_verdict(same: bool, one_of_many: bool, examined_before: int, examined_after: int, floor: int) -> str:
    """loopwrites' verdict words for one run: documents and index keys examined decide, never time; a statement that may
    change any of several documents is never proven, whatever its hash said."""
    from .bench import WORSE_RATIO
    if one_of_many:
        return "not_shown"
    if not same:
        return "rejected"
    if examined_after > examined_before * WORSE_RATIO and examined_after - examined_before > floor:
        return "costs_more"
    return "same_state_no_more_time"


def retarget(cmd: dict, to: str) -> dict:
    op = op_of(cmd)
    return {k: (to if k == op else v) for k, v in cmd.items()}


def run_write(sb, plan: dict, cfg_loops: dict, log=lambda msg: None, tables=None) -> dict:
    """The member's N per-item commands against the batched one(s), each side on a scratch copy (loopwrites' shape)."""
    from .engines.base import QueryError
    from . import loopwrites
    from .loopbench import settings_of as loop_settings
    started = time.monotonic()
    cfg = loopwrites.settings_of(cfg_loops)
    lcfg = loop_settings(cfg_loops)
    out = {"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"],
           "write_loop": True, "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (plan["cand"].get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    mg = plan["mongo"]
    coll = mg["collection"]
    omit = list(getattr(sb, "omit_fields", []) or [])
    rec = {"index": 0, "rule": "bulk_write", "source": "mechanical"}
    said = {}
    floor = int(getattr(sb, "floor_rows", 0))
    for which, n in (("small", cfg["write_items_small"]), ("typical", cfg["write_items_typical"]), ("heavy", cfg["write_items_heavy"])):
        try:
            vals = write_items(sb, plan, n, lcfg)
        except QueryError as e:
            out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
            return out
        if not vals or len(vals) < 2:
            out["skip"] = "write_loop_values_not_chosen"
            return out
        per = [replace(mg["command"], v) for v in vals]
        left = sorted({nm for c in per for nm, _ in marks(c)})
        if left:
            from .blockers import runtime_detail
            out["skip"], out["why"] = "statement_known_at_run_time", runtime_detail(left)
            return out
        batch = batched_write(per, int(lcfg["chunk_size"]))
        qs = [s.get("q") for c in per for s in statements_of(c) if isinstance(s, dict) and isinstance(s.get("q"), dict)]
        target = {} if mg["op"] == "insert" or not qs else {"$or": qs}
        try:        # one run of each side: the examined counts that decide are exact; time is only shown
            b, a = _side(sb, coll, per, target, omit), _side(sb, coll, batch, target, omit)
        except QueryError as e:
            out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
            return out
        same = b["hash"] == a["hash"] and b["total"] == a["total"] and b["targeted"] == a["targeted"]
        ex_b, ex_a = b["docs_examined"] + b["keys_examined"], a["docs_examined"] + a["keys_examined"]
        run = {"items": len(vals), "statements_before": len(per), "statements_after": len(batch), "round_trips_before": len(per),
               "round_trips_after": len(batch), "same_final_state": same if not mg["one_of_many"] else None,
               "before": {"time_ms": b["time_ms"], "wal_bytes": 0, "examined": ex_b, "docs_examined": b["docs_examined"],
                          "keys_examined": b["keys_examined"], "targeted": b["targeted"], "write_errors": b["write_errors"]},
               "after": {"time_ms": a["time_ms"], "wal_bytes": 0, "examined": ex_a, "docs_examined": a["docs_examined"],
                         "keys_examined": a["keys_examined"], "targeted": a["targeted"], "write_errors": a["write_errors"]}}
        if b["first_error"] or a["first_error"]:
            run["first_error"] = (b["first_error"] or a["first_error"])[:200]
        out["runs"][which] = {"items": len(vals), "statements": len(per), "baseline": run["before"]}
        rec[which] = run
        words = (f"targeted documents {'the same' if same else 'differ'}; examined {ex_b:,} -> {ex_a:,}; commands {len(per)} -> {len(batch)}; "
                 f"time in the session {b['time_ms']:.0f} -> {a['time_ms']:.0f} ms")
        v = write_verdict(same, mg["one_of_many"], ex_b, ex_a, floor)
        said[which] = (v, (ONE_OF_MANY + "; " if v == "not_shown" else "") + words)
        log(f"loop {plan['id']} ({plan.get('symbol') or plan['site_id']}) bulk_write N={len(vals)}: {said[which][0]}: {said[which][1]}")
    order = ("rejected", "not_shown", "costs_more")
    worst = next((said[k] for o in order for k in said if said[k][0] == o), None)
    rec["verdict"], rec["reason"] = worst or ("same_state_no_more_time", "; ".join(f"{k}: {v[1]}" for k, v in said.items()))
    out["variants"].append(rec)
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def writes_doc(inventory: dict, cfg: dict, left_out: set) -> dict:
    """writes.json on engine `mongodb`: why each write call site has no write candidate of its own (writes.py's
    vocabulary). A runnable one is measured where a loop sends it once per item, not alone."""
    from collections import Counter
    from . import engines, writes as W
    from .rank import site_role
    rows = []
    tables = {(t.get("name") or "").lower() for t in (inventory or {}).get("tables") or []}
    for s in (inventory or {}).get("call_sites") or []:
        if not W.is_write(s) or s.get("is_test") or s.get("role") == "test":
            continue
        row = {"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "statement": s.get("statement"),
               "engine": s.get("engine") or "", "role": s.get("role") or "", "sql_hash": s.get("sql_hash"), "in_loop": bool(s.get("in_loop"))}
        rows.append(row)
        e = s.get("engine") or ""
        if e and e != "mongodb":
            row["reason"] = "write_engine_not_benchmarkable" if e not in engines.supported() else "write_other_engine"
            continue
        if (s.get("role") or "") in left_out or site_role(s) in left_out:
            row["reason"] = "write_role_left_out"
            continue
        try:
            cmd = json.loads(s.get("sql") or "")
        except ValueError:
            cmd = None
        op = op_of(cmd) or next((k for k in WRITES if isinstance(cmd, dict) and k in cmd), None)
        if op is None:
            row["reason"] = "write_no_statement_text"
            continue
        coll = cmd.get(op)
        q, u, _ = parts(cmd) if write_rule(cmd)[0] else (None, None, None)
        if not isinstance(coll, str) or MARK.match(coll) or isinstance(q, str) or isinstance(u, str):
            row["reason"] = "write_has_run_time_parts"
        elif coll.lower() not in tables:
            row["reason"], row["tables_missing"] = "write_table_not_defined", [coll]
        else:
            row["reason"] = "write_engine_not_run"
    why = Counter(r["reason"] for r in rows if r.get("reason"))
    return {"schema_version": W.SCHEMA_VERSION, "generated_at": W.now(), "engine": "mongodb", "settings": cfg, "sites": rows,
            "summary": {"write_sites": len(rows), "candidates": 0, "sites_with_candidate": 0, "by_kind": {},
                        "not_built": dict(why.most_common()), "index_variants": 0}, "definitions": {}}


def write_outcome(plan: dict, result: dict | None) -> dict:
    """loopwrites' outcome, with the examined counts that decided it (never judged again on time: loopwrites.rejudge)."""
    from . import loopwrites
    o = loopwrites.member_outcome({k: v for k, v in plan.items() if k != "mongo_loop"}, result)
    rec = ((result or {}).get("variants") or [None])[0] or {}
    runs = (o.get("evidence") or {}).get("runs")
    if runs is not None:
        for k, r in runs.items():
            got = rec.get(k) or {}
            r["examined_before"] = (got.get("before") or {}).get("examined")
            r["examined_after"] = (got.get("after") or {}).get("examined")
        o["evidence"]["examined_decides"] = True
        if (plan.get("mongo") or {}).get("one_of_many"):
            o["evidence"]["why"] = ONE_OF_MANY
    return o
