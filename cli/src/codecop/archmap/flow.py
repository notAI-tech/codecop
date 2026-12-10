"""Which call feeds which block of a page: the result of a data call followed by name, inside a file and across files
(parsed, no model). Text-level and bounded; what it cannot follow stays unknown, never guessed.

A call of the page sits on a line of a file (the map's call links). From there:
- the names the call's statement declares hold its result: `const { data, isLoading } = useGetTotals(..)`,
  `const totals = await fetchTotals()`, `const [a, b] = ..`; status names of a query (isLoading, error, refetch ..) do not;
- a name filled or reassigned from data holds it (`totals.set(k, row.n)`, `sum += row.n`), and inside a loop or a callback
  the item stands for what is looped over;
- a flag or a handler (`disabled`, `isBusy`, `onSelect`) and a name read only for a query's status (`query.isFetching`, `q.isError`) carries nothing;
- a name declared from an expression that uses such a name holds it too (`const rows = data?.rows ?? []`,
  `const view = useMemo(() => build(data), [data])`), in source order, twice over;
- a hook or helper file: what its functions return (`return { totals, rows: list }`, `return query`) carries the calls
  of those names to the file that calls it, key by key (`const { totals } = useCosts()` gets the call behind `totals`);
- a prop: `<Child rows={view.rows} />` gives the child file's name `rows` (and `props.rows`) the calls of the expression,
  followed down `depth` files.
A span of a file (a block) is fed by the calls of the names it mentions. The response fields behind a name go with it
(`<Chart rows={data.byMonth} />` gives the child's `rows` the field `byMonth`; a name made from `rows` keeps it), so a
block says which field of a shared response it shows; failing that the fields it reads off the name (`totals.spendUsd`). Nothing is said about a span that mentions no such name.
"""

from __future__ import annotations

import re
from collections import defaultdict

STATUS = {"isLoading", "isError", "error", "isFetching", "refetch", "status", "isPending", "isSuccess", "mutate", "mutateAsync",
          "loading", "fetchStatus", "isRefetching", "failureReason", "isPlaceholderData", "dataUpdatedAt", "fetchNextPage",
          "hasNextPage", "isFetchingNextPage", "reset", "isIdle", "isStale", "errorUpdatedAt", "remove"}
# a flag or a handler is not data: `disabled`, `isBusy`, `onSelect` carry no call's result
FLAG = re.compile(r"^(?:is|has|can|should|show|hide|on|set|handle)[A-Z]|^(?:disabled|busy|loading|enabled|open|visible|pending|ready|failed|selected|active|"
                  r"checked|expanded|collapsed)$|(?:Busy|Loading|Disabled|Failed|Pending|Open|Visible|Enabled)$")
HANDLER = re.compile(r"\s*(?:async\s*)?(?:\([^()]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=>]{1,80})?=>|\s*(?:async\s+)?function\b|\s*(?:React\.)?useCallback\(")
METHODS = {"map", "length", "filter", "find", "some", "reduce", "slice", "sort", "forEach", "toFixed", "toLocaleString", "every", "includes", "join",
           "has", "get", "keys", "values", "entries", "flatMap", "concat", "at", "size", "toString", "then", "catch"}
WRAPPER = {"data", "result", "results", "response", "body", "payload", "json"}        # the envelope around a response, not a field of it
MEMBER = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\??\.([A-Za-z_$][\w$]*)")
DECL = re.compile(r"\b(?:const|let|var)\s+(\{[^{}=]*(?:\{[^{}]*\}[^{}=]*)*\}|\[[^\]=]*\]|[A-Za-z_$][\w$]*)\s*(?::[^=;\n]{0,80})?=(?!=|>)")
FOR_OF = re.compile(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+(\{[^{}]*\}|\[[^\]]*\]|[A-Za-z_$][\w$]*)\s+(?:of|in)\s+([^\n{]{1,160})")
EACH = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?:\??\.[A-Za-z_$][\w$]*){0,3}\??\.(?:map|forEach|filter|flatMap|find|some|every)\(\s*(?:async\s*)?\(?\s*(\{[^{}()]*\}|\[[^\]()]*\]|[A-Za-z_$][\w$]*)\s*[,)=]")
FILLED = re.compile(r"(?m)^\s*([A-Za-z_$][\w$]*)(?:\.(?:set|push|add|unshift|append)\(|\[[^\]\n]{1,60}\]\s+[+\-*]?=(?!=)|\s+[+\-*]?=(?![=>])\s)")
IDENT = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)")
PROPS = re.compile(r"\bprops\.([A-Za-z_$][\w$]*)")
RETURN_OBJ = re.compile(r"(?:\breturn\s*|=>\s*\(\s*)\{([^{}]*)\}")
RETURN_NAME = re.compile(r"\breturn\s+([A-Za-z_$][\w$]*)\s*[;\n]")
TAG = re.compile(r"<([A-Z][\w.]*)\b")
PROP = re.compile(r"\b([A-Za-z_$][\w$]*)=\{")
IMPORT_NAMES = re.compile(r"""\bimport\s+(?:(\w+)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s*["']([^"']+)["']""")


def data_idents(text: str) -> set[str]:
    """The names a piece of code reads for their data: a name read only for a query's status (`query.isFetching`) is not one."""
    out = set()
    for mm in IDENT.finditer(text):
        nxt = re.match(r"\??\.([A-Za-z_$][\w$]*)", text[mm.end():mm.end() + 40])
        if not (nxt and nxt.group(1) in STATUS):
            out.add(mm.group(1))
    return out


def is_field(key: str) -> bool:
    return bool(key) and not key.isdigit() and key not in STATUS and key not in METHODS and key not in WRAPPER and not FLAG.search(key)


def reads_of(text: str) -> dict[str, set[str]]:
    """name -> the fields read straight off it (`data.totals` -> {data: {totals}})."""
    out: dict[str, set[str]] = defaultdict(set)
    for n, k in MEMBER.findall(text):
        if is_field(k):
            out[n].add(k)
    return out


def _split(text: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in text:
        depth += ch in "{[("
        depth -= ch in "}])"
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [x.strip() for x in out + [cur] if x.strip()]


def pairs_of(pattern: str) -> list[tuple[str, str]]:
    """(key, local name) of a declaration's left side: `{ data: rows, total }` -> [(data, rows), (total, total)]."""
    p = pattern.strip()
    if p[:1] not in "{[":
        return [("", p)]
    out = []
    for k, part in enumerate(_split(p[1:-1])):
        part = part.lstrip(".")
        if p[0] == "{" and ":" in part.split("=")[0]:
            key, rhs = (x.strip() for x in part.split(":", 1))
            if rhs[:1] in "{[":
                out += [(key, local) for _, local in pairs_of(rhs)]
            else:
                out.append((key, re.split(r"[=\s]", rhs)[0]))
        else:
            name = re.split(r"[=\s]", part)[0]
            out.append((name if p[0] == "{" else str(k), name))
    return [(k, n) for k, n in out if re.fullmatch(r"[A-Za-z_$][\w$]*", n)]


def _close(t: str, i: int, most: int = 8000) -> int:
    """The position after the bracket that closes the one at i."""
    depth, j = 0, i
    while j < len(t) and j - i < most:
        depth += t[j] in "([{"
        depth -= t[j] in ")]}"
        j += 1
        if depth <= 0:
            break
    return j


def _end(t: str, i: int, most: int = 4000) -> int:
    """The end of the statement whose initializer starts at i: a `;` or a line end outside every bracket."""
    depth, j = 0, i
    while j < len(t) and j - i < most:
        ch = t[j]
        depth += ch in "{[("
        depth -= ch in "}])"
        if depth < 0 or (depth == 0 and (ch == ";" or (ch == "\n" and t[i:j].strip() and not t[i:j].rstrip().endswith(("=", "(", ",", "?", ":", "&&", "||", "=>", "."))))):
            break
        j += 1
    return j


class FileFacts:
    """What one file says, whatever the page: its declarations, what it returns, the props it hands to components."""

    def __init__(self, text: str, resolve):
        self.text = text
        line = lambda pos: text.count("\n", 0, pos) + 1     # noqa: E731
        self.imported: dict[str, str] = {}
        for mm in IMPORT_NAMES.finditer(text):
            g = resolve(mm.group(3))
            for n in [mm.group(1)] + [x.split(" as ")[-1].strip() for x in (mm.group(2) or "").split(",")]:
                if g and n:
                    self.imported[n] = g
        raw = []                # (position, pairs, first line, last line, identifiers of the initializer, functions it calls)
        for mm in DECL.finditer(text):
            end = _end(text, mm.end())
            init = text[mm.end():end]
            if HANDLER.match(init):
                continue        # a function kept in a name (a handler, a callback) is not data
            raw.append((mm.start(), pairs_of(mm.group(1)), line(mm.start()), line(end), data_idents(init) | set(PROPS.findall(init)),
                        set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\(", init)), reads_of(init)))
        # a name filled or reassigned from data holds it too: `totals.set(k, row.n)`, `sum += row.n`, `list = rows.filter(..)`
        for mm in FILLED.finditer(text):
            end = _end(text, mm.end())
            raw.append((mm.start(1), [("", mm.group(1))], line(mm.start(1)), line(end), data_idents(text[mm.end():end]) - {mm.group(1)}, set(),
                        reads_of(text[mm.end():end])))
        # the item of a loop or of a callback stands for what is looped over, inside that loop only (`for (const x of rows)`,
        # `rows.forEach((row) => ..)`): a name declared or filled there from the item holds what `rows` holds
        inside = []             # (first position, last position, the item's names, the names looped over)
        for mm in FOR_OF.finditer(text):
            inside.append((mm.start(), _close(text, mm.end()) if text[mm.end():mm.end() + 1] == "{" else mm.end() + 200,
                           {n for _, n in pairs_of(mm.group(1))}, data_idents(mm.group(2))))
        for mm in EACH.finditer(text):
            inside.append((mm.start(), _close(text, text.index("(", mm.end(1))), {n for _, n in pairs_of(mm.group(2))}, {mm.group(1)}))
        for _ in range(2):      # a loop inside a loop
            for a, b, _, over in inside:
                for a2, b2, items, over2 in inside:
                    if a2 <= a < b2 and (a2, b2) != (a, b) and over & items:
                        over |= over2
        for pos, pairs, a, b, idents, called, _ in raw:
            for a2, b2, items, over in inside:
                if a2 <= pos < b2 and idents & items:
                    idents |= over
        self.decls = [d[1:] for d in sorted(raw, key=lambda d: d[0])]      # (pairs, first line, last line, identifiers, functions called, fields read)
        self.returns = []       # (key, value name); key "*" for a bare name
        for mm in RETURN_OBJ.finditer(text):
            for part in _split(mm.group(1)):
                key, _, val = part.lstrip(".").partition(":")
                names = IDENT.findall(val) if val else [key.strip()]
                for n in names[:3]:
                    self.returns.append((key.strip(), n))
        self.returns += [("*", n) for n in RETURN_NAME.findall(text)]
        self.tags = []          # (component, position, [(prop, identifiers of its expression)])
        for mm in TAG.finditer(text):
            end, depth = mm.end(), 0
            while end < len(text) and end - mm.end() < 1500:
                ch = text[end]
                depth += ch == "{"
                depth -= ch == "}"
                if ch == ">" and depth <= 0:
                    break
                end += 1
            attrs = text[mm.end():end]
            props = []
            for pm in PROP.finditer(attrs):
                e = _end(attrs, pm.end(), 600)
                expr = attrs[pm.end():e]
                props.append((pm.group(1), data_idents(expr) | set(PROPS.findall(expr)), reads_of(expr)))
            if props:
                self.tags.append((mm.group(1).split(".")[0], mm.start(), props))


class Flow:
    """The calls of one page followed through its files. `seeds`: {file: {line: call}}; `order`: files, importers first."""

    def __init__(self, facts, order: list[str], seeds: dict[str, dict[int, str]], depth: int = 4):
        self.tracked: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.fields: dict[str, dict[str, dict[str, set[str]]]] = defaultdict(dict)     # file -> name -> key -> calls (a hook's result)
        self.keys: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))    # file -> name -> the response fields it was made from

        def made_from(f: str, idents: set, reads: dict) -> set[str]:
            """The response fields behind an expression: those its names were made from, else the fields it reads off them."""
            out: set[str] = set()
            for n in idents & self.tracked[f].keys():
                out |= self.keys[f].get(n) or reads.get(n) or set()
            return out
        returns: dict[str, dict[str, set[str]]] = {}
        level = {order[0]: 0} if order else {}

        def settle(f: str) -> None:
            ff, tr = facts(f), self.tracked[f]
            for _ in range(2):
                for pairs, a, b, idents, called, reads in ff.decls:
                    # a data call of its own, or a hook's result: the names hold that, not what was passed in as arguments
                    got = {c for ln, c in (seeds.get(f) or {}).items() if a <= ln <= b}
                    hook = None if got else next((returns[ff.imported[c]] for c in called if c in ff.imported and returns.get(ff.imported[c])), None)
                    behind: set[str] = set()
                    if not got and not hook:
                        for n in idents & tr.keys():
                            got |= tr[n]
                        behind = made_from(f, idents, reads)
                    for key, local in pairs:
                        if local in STATUS or key in STATUS or FLAG.search(local):
                            continue
                        mine = set(got)
                        if hook:
                            mine |= hook.get(key) or hook.get("*") or (set().union(*hook.values()) if not key else set())
                            if not key:
                                self.fields[f][local] = hook
                        if mine:
                            tr[local] |= mine
                            for k in sorted(behind or ({key} if is_field(key) else set()))[:4]:
                                self.keys[f][local].add(k)
        for f in reversed(order):           # what hook and helper files return, the files they use first
            if not f.endswith((".ts", ".js", ".mjs", ".tsx", ".jsx")):
                continue
            ff = facts(f)
            if not (seeds.get(f) or any(returns.get(g) for g in ff.imported.values())):
                continue
            settle(f)
            ret: dict[str, set[str]] = defaultdict(set)
            for key, n in ff.returns:
                if self.tracked[f].get(n):
                    ret[key] |= self.tracked[f][n]
            if ret:
                returns[f] = dict(ret)
        for f in order:                     # then down the tree: a prop carries its calls into the component it is given to
            ff = facts(f)
            if not (seeds.get(f) or self.tracked.get(f) or any(returns.get(g) for g in ff.imported.values())):
                continue
            settle(f)
            if level.get(f, 0) >= depth:
                continue
            for comp, _, props in ff.tags:
                g = ff.imported.get(comp)
                if not g:
                    continue
                for prop, idents, reads in props:
                    got = set().union(*[self.tracked[f][n] for n in idents & self.tracked[f].keys()] or [set()])
                    if got and prop not in STATUS and not FLAG.search(prop):
                        self.tracked[g][prop] |= got
                        self.keys[g][prop] |= set(sorted(made_from(f, idents, reads))[:4])
                        level.setdefault(g, level.get(f, 0) + 1)

    def of_span(self, facts, f: str, a: int, b: int) -> tuple[list[str], list[str]]:
        """(calls feeding characters a..b of file f, fields read off the names that carry them)."""
        tr = self.tracked.get(f)
        if not tr:
            return [], []
        body = facts(f).text[a:b]
        names = (data_idents(body) | set(PROPS.findall(body))) & tr.keys()
        calls: set[str] = set()
        fields: list[str] = []
        for n in sorted(names):
            keys = re.findall(rf"(?<![\w$.]){re.escape(n)}\??\.([A-Za-z_$][\w$]*)", body)
            hook = self.fields.get(f, {}).get(n)
            narrowed = set().union(*[hook[k] for k in keys if k in hook] or [set()]) if hook else set()
            calls |= narrowed or tr[n]
            behind = sorted(self.keys.get(f, {}).get(n) or ())
            for k in behind or [f"{n}.{k}" for k in dict.fromkeys(keys) if is_field(k)]:
                if k not in fields:
                    fields.append(k)
        return sorted(calls), fields[:6]
