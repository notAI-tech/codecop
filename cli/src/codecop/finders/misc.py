"""Smaller finders, each about one library or idiom.

per_row_display: a Django admin list (list_display) whose columns or row text follow relations; a DRF or
Django serializer field that follows a relation per row.
text_key: an email or username stored or looked up without the case normalisation another path applies; text cut by
bytes (Go `s[:n]` after a length check, Elixir binary_part, Python `.encode()[:n]`).
money_units: a helper that turns text into an amount (separators, scale, cents).
orphan_dispatch: a job or event type sent by a string name that no handler names.
map_order: Go: a map ranged into a slice that is then cut or taken in order, with no sort.
left_join_where: a LEFT JOIN whose joined table is filtered in the WHERE (an inner join in effect).
slow_hash: a password hash or compare (bcrypt, argon2, scrypt, pbkdf2) inside a loop over rows.
"""

from __future__ import annotations

import ast
import re

from . import place


def _strings(value):
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return {item.value for item in value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    return set()


def _display_reads(cls, cols, known):
    """Only methods displayed by this admin, and only attributes on their actual row argument."""
    reads = {c.rsplit("__", 1)[0] for c in cols if "__" in c and not c.startswith("__")}
    for method in cls.body:
        if not isinstance(method, ast.FunctionDef) or method.name not in cols:
            continue
        position = 0 if method.name == "__str__" else 1
        if len(method.args.args) <= position:
            continue
        row = method.args.args[position].arg
        called = {call.func for call in ast.walk(method) if isinstance(call, ast.Call)}
        for node in ast.walk(method):
            if not isinstance(node, ast.Attribute):
                continue
            if isinstance(node.value, ast.Name) and node.value.id == row and node.attr in known:
                reads.add(node.attr)
            # A direct method call (row.name.upper()) isn't enough evidence of a relation.
            if node in called and node.attr not in {"all", "count", "exists", "filter", "get", "first", "last"}:
                continue
            inner = node.value
            if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name) and inner.value.id == row:
                reads.add(inner.attr)
    return reads


def _classes(sources, marker):
    for s in sources:
        if marker not in s.text:
            continue
        try:
            tree = ast.parse(s.text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef):
                yield s, cls


def _foreign_keys(cls):
    """Map explicitly declared forward keys to whether select_related() follows them."""
    keys = {}
    for st in cls.body:
        if not isinstance(st, ast.Assign) or not isinstance(st.value, ast.Call):
            continue
        if not isinstance(st.value.func, ast.Attribute) or st.value.func.attr != "ForeignKey":
            continue
        nullable = next((kw.value for kw in st.value.keywords if kw.arg == "null"), None)
        for name in st.targets:
            if isinstance(name, ast.Name):
                keys[name.id] = nullable is None or isinstance(nullable, ast.Constant) and nullable.value is False
    return keys


def find_display(ctx) -> list[dict]:
    out = []
    sources = list(ctx.sources(("python",)))
    # A model's __str__ is relevant only when this admin actually displays that model's row text.
    row_text = {cls.name: _display_reads(cls, {"__str__"}, set()) for _, cls in _classes(sources, "def __str__")}
    foreign_keys = {cls.name: _foreign_keys(cls) for _, cls in _classes(sources, "ForeignKey")}
    for s, cls in _classes(sources, "ModelAdmin"):
        bases = [b.value if isinstance(b, ast.Subscript) else b for b in cls.bases]
        if not any(isinstance(b, ast.Name) and b.id == "ModelAdmin" or
                   isinstance(b, ast.Attribute) and b.attr == "ModelAdmin" for b in bases):
            continue
        attrs = {target.id: st.value for st in cls.body if isinstance(st, (ast.Assign, ast.AnnAssign))
                 for target in (st.targets if isinstance(st, ast.Assign) else [st.target]) if isinstance(target, ast.Name)}
        cols = _strings(attrs.get("list_display"))
        selected = attrs.get("list_select_related")
        if not cols or isinstance(selected, ast.Constant) and selected.value is True:
            continue
        loaded = _strings(selected)
        for method in cls.body:
            if isinstance(method, ast.FunctionDef) and method.name == "get_queryset":
                for call in ast.walk(method):
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in {"select_related", "prefetch_related"}:
                        loaded.update(arg.value for arg in call.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str))
        known = {c.split("__")[0] for key in ("search_fields", "list_filter", "ordering")
                 for c in _strings(attrs.get(key)) if "__" in c}
        reads = _display_reads(cls, cols, known)
        models = [b.slice for b in cls.bases if isinstance(b, ast.Subscript)]
        models += [arg for dec in cls.decorator_list if isinstance(dec, ast.Call)
                   and isinstance(dec.func, ast.Attribute) and dec.func.attr == "register" for arg in dec.args]
        for model in models:
            if not isinstance(model, ast.Name):
                continue
            if "__str__" in cols:
                reads.update(row_text.get(model.id, ()))
            # Django's default ChangeList calls select_related() for a direct FK
            # column. That implicitly loads the non-null forward foreign keys.
            keys = foreign_keys.get(model.id, {})
            if cols.intersection(keys) and (selected is None or isinstance(selected, ast.Constant) and selected.value is False):
                loaded.update(field for field, required in keys.items() if required)
        missing = sorted(r for r in reads if not any(p == r or p.startswith(r + "__") for p in loaded))
        if missing:
            out.append(place("per_row_display", s, cls.lineno, [
                f"list columns follow {', '.join(missing[:4])} without a matching eager load in this admin"
            ], function=cls.name))
    return out


EMAIL_LOOKUP = re.compile(r"(?i)WHERE\s+(?:[\w\"]+\.)?\"?email\"?\s*=|\bemail\"?\s*=\s*(?:\$\d|\?|:\w+|%s)|"
                          r"\b(?:filter|filter_by|get|exclude)\(\s*(?:\w+\.)?email\s*=|\.email\s*==\s*|"
                          r"where\s*:\s*\{\s*email\b|find(?:One|Unique|First)\w*\(\s*\{\s*(?:where\s*:\s*\{\s*)?email\b|findOneBy\(\s*\{\s*email\b|"
                          r"Where\(\s*\"email\s*=|\b(?:def|func|async\s+\w+|function)\s+\w*(?:[Bb]y_?[Ee]mail)\w*\s*\(")
EMAIL_NORM = re.compile(r"(?i)email\w*[^\n]{0,40}\.(?:lower|toLowerCase|ToLower|casefold|downcase)\(|(?:lower|ToLower|toLowerCase)\([^)]*email|"
                        r"__iexact|citext|LOWER\(\s*email|mode:\s*['\"]insensitive|normalize_email|normalizeEmail|EqualFold")
BYTE_CUT = {"go": re.compile(r"if\s+len\((\w+(?:\.\w+)?)\)\s*>\s*(\w+)\s*\{\s*\n?\s*\1\s*=\s*\1\[\s*:\s*\2\s*\]|\b(\w+)\[\s*:\s*(?:max\w*|\w*[Ll]en\w*|\d{2,})\s*\]"),
            "elixir": re.compile(r"\bbinary_part\("),
            "python": re.compile(r"\.encode\([^)]*\)\s*\[\s*:"),
            "typescript": re.compile(r"Buffer\.from\([^)]*\)\.(?:slice|subarray)\(\s*0|\.substring\(\s*0\s*,\s*\w*[Bb]ytes")}


def find_text(ctx) -> list[dict]:
    out = []
    srcs = list(ctx.sources())
    normalised = any(EMAIL_NORM.search(s.nocom) for s in srcs)
    for s in srcs:
        done = set()
        for n, m in s.finditer(EMAIL_LOOKUP):
            fk = (s.func_at(n) or {}).get("start", n)
            if fk in done:
                continue
            done.add(fk)
            win = " ".join(s.lines[max(0, n - 6):n + 1])
            if EMAIL_NORM.search(win):
                continue
            out.append(place("text_key", s, n, [f"email used as a lookup key with no case normalisation nearby: {s.line(n).strip()[:140]}",
                                                "another path normalises emails" if normalised else "no path in the code normalises emails"]))
        rx = BYTE_CUT.get(s.lang)
        if rx:
            for n, m in s.finditer(rx):
                ln = s.line(n)
                if s.lang == "go" and re.search(r"\[\]byte|bytes\.|\bb\[|buf\[|data\[|body\[", ln) and "string" not in ln:
                    continue
                out.append(place("text_key", s, n, [f"text cut by bytes: {ln.strip()[:140]}"]))
    # a case-sensitive unique e-mail or username while some path lowercases it
    if normalised:
        for s in srcs:
            for n, m in s.finditer(UNIQUE_EMAIL_CODE):
                out.append(place("text_key", s, n, [f"case-sensitive unique key: {s.line(n).strip()[:140]}", "another path lowercases e-mails"]))
        for rel in ctx.schema:
            text = ctx.text(rel)
            from .src import Src
            s = Src(rel, text, "sql")
            for n, ln in enumerate(s.lines, 1):
                if UNIQUE_EMAIL_SCHEMA.search(ln) and not re.search(r"(?i)citext|lower\(|COLLATE", ln):
                    out.append(place("text_key", s, n, [f"case-sensitive unique key: {ln.strip()[:140]}", "another path lowercases e-mails"]))
    return out


UNIQUE_EMAIL_CODE = re.compile(r"\b(?:email|username)\s*=\s*models\.\w+Field\([^\n]*unique\s*=\s*True|"
                               r"Column\(\s*['\"]?(?:email|username)['\"]?[^\n]*unique\s*=\s*True|"
                               r"\b(?:Email|Username)\s+string[^\n]*uniqueIndex|@Column\(\{[^\n]*unique:\s*true[^\n]*\}\)\s*(?:email|username)")
UNIQUE_EMAIL_SCHEMA = re.compile(r"(?i)^\s*[\"`]?(?:email|username)[\"`]?\s+(?:String|VARCHAR|TEXT|character varying)[^\n]*(?:@unique|\bUNIQUE\b)|"
                                 r"CREATE\s+UNIQUE\s+INDEX[^\n]*\(\s*[\"`]?(?:email|username)[\"`]?\s*\)")


MONEY_FN = re.compile(r"(?i)(?:def|func|function|fn)\s+(?:\([^)]*\)\s*)?(\w*(?:parse|to|from|normali[sz]e|convert|format)\w*"
                      r"(?:amount|money|price|currency|cents|minor|decimal|idr|rupiah|value)\w*)\s*\(|"
                      r"(?:const|let)\s+(\w*(?:parse|normali[sz]e|convert)\w*(?:amount|money|price|cents|minor)\w*)\s*=")
SEP = re.compile(r"""(?i)replace(?:All)?\(\s*\w*\s*,?\s*["'`][.,]["'`]|Replace(?:All)?\(\s*\w+\s*,\s*"[.,]"|\*\s*100\b|/\s*100\b|\bcents\b|minor""")


def find_money(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        for n, m in s.finditer(MONEY_FN):
            body = s.body(n)[0]
            if SEP.search(body) or re.search(r"(?i)strconv\.Parse|parseFloat|Decimal\(|float\(|parseInt|Number\(", body):
                out.append(place("money_units", s, n, [f"amount parsed or converted: {s.line(n).strip()[:140]}"]))
        # separators stripped or swapped in money code (a file or function named for amounts)
        for n, m in s.finditer(SEP_STRIP):
            f = s.func_at(n)
            if re.search(r"(?i)money|amount|price|currenc|decimal|cents|payment|invoice|ledger", s.rel + " " + (f["name"] if f else "")):
                out.append(place("money_units", s, n, [f"separator removed or swapped in amount text: {s.line(n).strip()[:140]}"]))
    return out


SEP_STRIP = re.compile(r"""NewReplacer\(\s*"[.,]"|[Rr]eplace(?:All)?\(\s*(?:\w+\s*,\s*)?["'`/][.,\\]+["'`/]g?\s*,\s*["'`]{2}|\.translate\(|"""
                       r"""\.replace\(\s*['"][.,]['"]\s*,\s*['"][.,]?['"]\)""")


DISPATCH = re.compile(r"""\b(?:enqueue\w*|add_?job|addJob|send_?task|sendTask|dispatch\w*|publish\w*|emit|Enqueue\w*|NewTask|queue\.add|"""
                      r"""\.add|delay|apply_async|job_type|jobType|type)\s*[(=:]\s*\(?\s*["'`]([a-z][\w.:-]{3,})["'`]""")


def find_dispatch(ctx) -> list[dict]:
    out = []
    srcs = list(ctx.sources())
    from collections import Counter
    named = Counter(m for s in srcs for m in re.findall(r"[\w.:-]{4,}", s.text))
    for s in srcs:
        for n, m in s.finditer(DISPATCH):
            name = m.group(1)
            if not re.search(r"[._:-]", name) or named[name] > 1:
                continue
            ln = s.line(n)
            if re.search(r"(?i)\b(?:headers?|content-type|mime|event_type\s*==|case\b|log|console|print)\b", ln):
                continue
            out.append(place("orphan_dispatch", s, n, [f"'{name}' is sent here and named nowhere else in the code: {ln.strip()[:140]}"]))
    return out


GO_RANGE = re.compile(r"for\s+(\w+)(?:\s*,\s*(\w+))?\s*:=\s*range\s+(\w+(?:\.\w+)?)\s*\{")


def find_map_order(ctx) -> list[dict]:
    out = []
    for s in ctx.sources(("go",)):
        for n, m in s.finditer(GO_RANGE):
            coll = m.group(3).split(".")[-1]
            body, start = s.body(n)
            if not re.search(rf"\b{re.escape(coll)}\b\s*(?::=\s*make\(map|=\s*make\(map|\s+map\[|:=\s*map\[)", body) and \
                    not re.search(rf"\b{re.escape(coll)}\s+map\[", s.nocom):
                continue
            f = s.func_at(n)
            after = s.span(n, min(n + 40, f["end"] if f else len(s.lines)))
            if not re.search(r"append\(", after) or re.search(r"sort\.|slices\.Sort|SortFunc|SortStable", body):
                continue
            if re.search(r"\[\s*:\s*\w+\s*\]|\[0\]|break", after):
                out.append(place("map_order", s, n, [f"map {coll} ranged in Go's random order into a slice, then cut or taken first; no sort"]))
            elif f and re.search(r"^\s*return\s+\w+\s*$", after, re.M):
                out.append(place("map_order", s, n, [f"map {coll} ranged in Go's random order into the slice {f['name']} returns; no sort "
                                                     "(a caller that cuts or takes the first gets a random part)"]))
    return out


LEFT = re.compile(r"\bLEFT\s+(?:OUTER\s+)?JOIN\s+[\"`]?(?:\w+\.)?(\w+)[\"`]?(?:\s+(?:AS\s+)?(\w+))?\s+ON\b", re.I)


def find_left_join(ctx) -> list[dict]:
    out = []
    for st in ctx.statements():
        sql = st.get("sql") or ""
        w = re.search(r"\bWHERE\b(.*?)(?:\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|$)", sql, re.I | re.S)
        if not w:
            continue
        for m in LEFT.finditer(sql[:w.start()]):
            alias = m.group(2) if m.group(2) and m.group(2).upper() not in ("ON", "WHERE") else m.group(1)
            cond = re.findall(rf"\b{re.escape(alias)}\.(\w+)\s*(=|<>|!=|>|<|IN\b|LIKE\b)(?!\s*NULL)", w.group(1), re.I)
            if cond and not re.search(rf"\b{re.escape(alias)}\.\w+\s+IS\s+(?:NOT\s+)?NULL", w.group(1), re.I):
                s = ctx.src(st["file"])
                if s is not None:
                    out.append(place("left_join_where", s, int(st["line"]), [f"LEFT JOIN {m.group(1)} filtered in the WHERE on "
                                                                             f"{alias}.{cond[0][0]}: {sql[:200]}"]))
                break
    return out


HASH = re.compile(r"\bbcrypt\w*\.(?:compare|hash|Compare\w*|Generate\w*|checkpw|hashpw)\w*\(|\bargon2\w*\.(?:verify|hash)\(|"
                  r"\bPasswordHasher\(\)\.verify\(|\bcheck_password\(|\bverify_password\(|\bscrypt\w*\(|\bpbkdf2\w*\(|"
                  r"\bph\.verify\(|\bpwd_context\.verify\(|\bcompareSync\(|\bhashSync\(|"
                  r"\b(?:verify|compare|check|match)\w*(?:Hash|Password|Secret)\w*\(|\b(?:verify|compare|check)_\w*(?:hash|password|secret)\w*\(")
LOOP = re.compile(r"^\s*(?:for\b|while\b|\w+(?:\.\w+)*\.(?:forEach|map|filter|find|some|every)\s*\(|async\s+for\b)")


def find_hash(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        for n, m in s.finditer(HASH):
            f = s.func_at(n)
            lo = f["start"] if f else max(1, n - 15)
            loop = next((k for k in range(n, lo - 1, -1) if LOOP.match(s.line(k))), None)
            if loop is not None and n - loop <= 15:
                out.append(place("slow_hash", s, n, [f"password hash inside the loop at line {loop}: {s.line(n).strip()[:120]}"]))
    return out
