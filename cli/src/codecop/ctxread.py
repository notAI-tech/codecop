"""Readers the context layer (context.py) adds to the existing ones: facts the code states in text, read without running it.

  loop_bound   how many items a loop sees when the code bounds it: a LIMIT, .limit(N), take: N or [:N] on the read whose
               rows it iterates (a placeholder or a name resolved to a literal of every caller or a constant), or a
               parameter (or a record's field) every caller fills with a literal list
  text_origin  what the text a regex runs on is, read from the call: an error's text, a model's output capped by
               max_tokens, text with every whitespace removed first, or a parameter every caller fills with a setting
               or a constant (Python, JavaScript, TypeScript)
  uniques      unique keys a migration adds outside the table definition: SQL run by migration code (CREATE UNIQUE INDEX,
               partial ones with their WHERE), Django AddConstraint (UniqueConstraint, its condition), Sequelize addIndex
               and model indexes, Liquibase createIndex / addUniqueConstraint (XML)

Every fact carries the `path:line` that states it. A reader that cannot tell returns None: an unknown, never a bound.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

JVM = (".java", ".kt", ".scala")
JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_FAMILY = {".py": (".py",), ".go": (".go",), ".rb": (".rb",), ".cs": (".cs",), ".php": (".php",), **{e: JVM for e in JVM}, **{e: JS for e in JS}}
_TEST = re.compile(r"(^|/)(tests?|spec|__tests__|testdata|fixtures?)/|[._-](test|spec)\.\w+$|(^|/)test_[^/]*$|Tests?\.\w+$", re.I)
_SKIP = {"node_modules", ".git", "dist", "build", ".next", "vendor", "target", "__pycache__", ".venv", "venv", "out"}
_NOT_DEF = {"return", "new", "await", "yield", "throw", "if", "while", "for", "switch", "catch", "else", "case", "not", "and", "or", "in"}
_ENTRY_ANN = re.compile(r"^\s*@\s*(?:\w+\.)*(?:\w*Mapping|route|get|post|put|patch|delete|api_view|action|Get|Post|Put|Patch|Delete|"
                        r"Query|Mutation|Resolver|Subscribe|\w*Listener|\w*Handler|task|shared_task|job|cron|Scheduled|Cron|Event\w*)\b")
_COLL = re.compile(r"^(?:(?:java\.util\.)?(?:List|Set|Arrays|Collections|ImmutableList|ImmutableSet|Stream)\.(?:of|asList|singletonList|singleton|copyOf)"
                   r"|listOf|setOf|arrayOf|mutableListOf|persistentListOf)\s*\((.*)\)$", re.S)
_INT = re.compile(r"^\d{1,7}$")
_CONST = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_CAPS = (re.compile(r"\bLIMIT\s+(\d{1,7}|\?|\$\d+|:\w+|%s|%\(\w+\)s|@\w+)", re.I),
         re.compile(r"\.(?:limit|take|first|top)\(\s*(\d{1,7}|[A-Za-z_]\w*)\s*\)"),
         re.compile(r"\b(?:take|limit|max_results|maxResults|per_page|perPage)\s*[:=]\s*(\d{1,7}|[A-Za-z_]\w*)\b(?!\s*\()"),
         re.compile(r"\[\s*0?\s*:\s*(\d{1,7}|[A-Za-z_]\w*)\s*\]"),
         re.compile(r"\.slice\(\s*0\s*,\s*(\d{1,7}|[A-Za-z_]\w*)\s*\)"))
# methods that walk the collection itself: `entries.stream()` loops over `entries`
_ITER = {"stream", "iter", "iterator", "items", "values", "keys", "entrySet", "forEach", "each", "map", "filter", "sorted",
         "toList", "asList", "entries", "parallelStream", "all", "copy", "reversed"}
_MAX_FILES = 6000
_MAX_BYTES = 400_000


def _fact(value, at: str, reader: str, **more) -> dict:
    return {"value": value, "basis": "code", "at": at, "reader": reader, **more}


def _text(root: Path, rel: str, state: dict) -> str:
    texts = state.setdefault("texts", {})
    if rel not in texts:
        try:
            p = (root / rel).resolve()
            texts[rel] = p.read_text(encoding="utf-8", errors="replace") if root.resolve() in p.parents and p.stat().st_size <= _MAX_BYTES else ""
        except (OSError, ValueError):
            texts[rel] = ""
    return texts[rel]


def _files(root: Path, exts: tuple, state: dict) -> list[str]:
    """Source files of one language family, tests left out (a call from a test is not a caller in production)."""
    key = ("files", exts)
    if key not in state:
        out: list[str] = []
        for d, dirs, names in os.walk(root):
            dirs[:] = sorted(x for x in dirs if x not in _SKIP and not x.startswith("."))
            for n in sorted(names):
                rel = Path(d, n).relative_to(root).as_posix()
                if n.endswith(exts) and not _TEST.search(rel):
                    out.append(rel)
            if len(out) > _MAX_FILES:
                break
        state[key] = out
    return state[key]


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _close(text: str, start: int) -> int:
    """The index of the bracket that closes the one at `start` (-1: unbalanced); strings are skipped."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack, i, q = [], start, ""
    while i < len(text):
        ch = text[i]
        if q:
            if ch == "\\":
                i += 2
                continue
            if ch == q:
                q = ""
        elif ch in "\"'`":
            q = ch
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in ")]}":
            if not stack or stack.pop() != ch:
                return -1
            if not stack:
                return i
        i += 1
    return -1


def _split(args: str) -> list[str]:
    """Top-level comma-separated pieces of an argument list."""
    out, depth, cur, q, i = [], 0, [], "", 0
    while i < len(args):
        ch = args[i]
        if q:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(args):
                cur.append(args[i + 1])
                i += 2
                continue
            if ch == q:
                q = ""
        elif ch in "\"'`":
            q = ch
            cur.append(ch)
        elif ch in "([{<" and not (ch == "<" and not re.search(r"[A-Za-z_]$", "".join(cur))):
            depth += 1
            cur.append(ch)
        elif ch in ")]}>" and not (ch == ">" and depth == 0) and not (ch == ">" and "".join(cur).rstrip().endswith("-")):
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _param_name(piece: str, go: bool) -> str:
    p = re.sub(r"=.*$", "", piece, flags=re.S).strip()
    p = re.sub(r"^@\w+(\([^)]*\))?\s*", "", p).strip()
    if ":" in p:
        p = p.split(":", 1)[0]
    words = re.findall(r"[A-Za-z_$][\w$]*", p)
    if not words:
        return ""
    return words[0] if go or ":" in piece.split("=", 1)[0] else words[-1]


def _param_type(piece: str) -> str:
    """The type named in a parameter (`EventDraft draft`, `draft: EventDraft`), its last simple name."""
    p = re.sub(r"=.*$", "", piece, flags=re.S).strip()
    t = p.split(":", 1)[1] if ":" in p else " ".join(p.split()[:-1])
    names = re.findall(r"[A-Z][\w]*", re.sub(r"<.*>", "", t))
    return names[-1] if names else ""


def enclosing(text: str, line: int, fn: str):
    """(definition line, parameter pieces, decorated as an entry) of the function `fn` the line sits in; None when not found."""
    if not fn:
        return None
    lines = text.splitlines()
    pat = re.compile(r"(?<![\w$.])" + re.escape(fn) + r"\s*(?:<[^>()]*>)?\s*\(")
    for i in range(min(line, len(lines)) - 1, -1, -1):
        s = lines[i]
        m = pat.search(s)
        if not m:
            continue
        before = s[:m.start()].strip()
        last = (re.findall(r"[\w$]+", before) or [""])[-1]
        if not (re.search(r"\b(def|function|func|fun|sub)\s*(\([^)]*\)\s*)?$", before) or before.endswith(("async", "static"))
                or (last and last not in _NOT_DEF and re.search(r"[\w>\]?]\s*$", before) and not before.endswith("="))):
            continue
        pos = sum(len(x) + 1 for x in lines[:i]) + m.end() - 1
        end = _close(text, pos)
        if end < 0:
            return None
        k = i - 1
        while k >= 0 and lines[k].strip().startswith("@") is False and not lines[k].strip():
            k -= 1
        entry = False
        while k >= 0 and lines[k].strip().startswith("@"):
            entry = entry or bool(_ENTRY_ANN.match(lines[k]))
            k -= 1
        return i + 1, _split(text[pos + 1:end]), entry
    return None


_DEF_LINE = re.compile(r"^\s*(?:(?:public|private|protected|internal|static|final|async|override|suspend|export|default|"
                       r"synchronized|abstract|open)\s+)*(?:def|function|func|fun|[\w<>\[\],.?]+)\s+\w+\s*\(|"
                       r"^\s*(?!(?:if|for|while|switch|catch|synchronized|with|elif|except)\b)\w+\s*\([^;]*\)\s*\{\s*$")


def block(root: Path, rel: str, line: int) -> str:
    """The text of the function the line sits in: from the nearest definition above it to the next one below."""
    lines = _text(Path(root), rel, {}).splitlines() if rel and line else []
    if not lines or line > len(lines):
        return ""
    top = next((i for i in range(line - 1, -1, -1) if _DEF_LINE.match(lines[i]) and not re.match(r"^\s*(return|new|throw|else)\b", lines[i])), 0)
    end = next((i for i in range(line, len(lines)) if _DEF_LINE.match(lines[i]) and not re.match(r"^\s*(return|new|throw|else)\b", lines[i])), len(lines))
    return "\n".join(lines[top:end])


def _calls(root: Path, rel: str, name: str, state: dict, new: bool = False):
    """(file, line, args) of every call of `name` outside tests, in the files of the same language; None when the name is
    also passed around as a value (a reference: its calls are not all visible)."""
    ext = Path(rel).suffix
    pat = re.compile((r"\bnew\s+" if new else r"(?<![\w$])") + re.escape(name) + r"\s*(?:<[^>()]*>)?\s*\(")
    ref = re.compile(r"::\s*" + re.escape(name) + r"\b|[,(]\s*(?:this\.|self\.)?" + re.escape(name) + r"\s*[,)]")
    out = []
    for f in _files(root, _FAMILY.get(ext, (ext,)), state):
        t = _text(root, f, state)
        if name not in t:
            continue
        if not new and ref.search(t):
            return None
        for m in pat.finditer(t):
            head = t[max(0, m.start() - 40):m.start()]
            if not new and (re.search(r"\b(def|function|func|fun)\s+$", head) or re.search(r"[\w>\]?]\s+$", head)
                            and not re.search(r"\b(return|await|yield|throw|new|=|in|not|and|or|else)\s+$", head)):
                continue        # a definition (or a declaration), not a call
            end = _close(t, m.end() - 1)
            if end < 0:
                return None
            out.append((f, _line(t, m.start()), _split(t[m.end():end])))
    return out


def _const(root: Path, files: list[str], name: str, state: dict) -> tuple[int, str] | None:
    pat = re.compile(r"\b" + re.escape(name) + r"\s*(?::\s*\w+\s*)?=\s*(\d{1,7})\s*[;\n]")
    for f in files:
        t = _text(root, f, state)
        m = pat.search(t)
        if m:
            return int(m.group(1)), f"{f}:{_line(t, m.start())}"
    return None


def _scalar(root: Path, f: str, arg: str, state: dict) -> tuple[int, str] | None:
    a = arg.strip()
    if "=" in a and re.match(r"^\w+\s*=[^=]", a):
        a = a.split("=", 1)[1].strip()
    if _INT.match(a):
        return int(a), ""
    if _CONST.match(a.split(".")[-1]):
        return _const(root, [f], a.split(".")[-1], state)
    return None


def _count(arg: str) -> int | None:
    a = arg.strip()
    if re.match(r"^\w+\s*=[^=]", a):
        a = a.split("=", 1)[1].strip()
    m = _COLL.match(a)
    inner = m.group(1) if m else None
    if inner is None:
        for o, c in (("[", "]"), ("(", ")")):
            if a.startswith(o) and _close(a, 0) == len(a) - 1 and (o == "[" or "," in a):
                inner = a[1:-1]
        g = re.match(r"^\[\]\s*\*?[\w.]+\s*\{(.*)\}$", a, re.S)       # Go []T{...}
        if g:
            inner = g.group(1)
    if inner is None:
        return None
    items = [x for x in _split(inner) if x]
    if any(x.startswith(("*", "...")) for x in items):
        return None
    return len(items)


def _by_callers(root: Path, rel: str, fn: str, index: int, name: str, scalar: bool, state: dict, new: bool = False,
                kw: str = "") -> dict | None:
    """The largest literal every caller of `fn` passes at `index` (or as keyword `kw`): a count of items for a list, the
    value for a number. None unless every visible call passes one."""
    calls = _calls(root, rel, fn, state, new)
    if not calls:
        return None
    best, at = None, ""
    for f, line, args in calls:
        named = [a for a in args if re.match(r"^(\w+)\s*[=:](?![=:])", a) and a.split("=", 1)[0].split(":", 1)[0].strip() == (kw or name)]
        arg = named[0] if named else (args[index] if index < len(args) and not re.match(r"^\w+\s*=[^=]", args[index]) else None)
        if arg is None:
            return None
        if scalar:
            got = _scalar(root, f, arg, state)
            n, where = (got if got else (None, ""))
        else:
            n, where = _count(arg), ""
        if n is None:
            return None
        if best is None or n > best:
            best, at = n, where or f"{f}:{line}"
    return {"value": best, "at": at, "calls": len(calls)}


def _record_field(root: Path, rel: str, type_name: str, field: str, state: dict):
    """(index, file) of `field` among the components of a record / data class `type_name` (positional constructor)."""
    pat = re.compile(r"\b(?:record|data\s+class|case\s+class)\s+" + re.escape(type_name) + r"\s*(?:<[^>]*>)?\s*\(")
    for f in _files(root, _FAMILY.get(Path(rel).suffix, (Path(rel).suffix,)), state):
        t = _text(root, f, state)
        m = pat.search(t) if type_name in t else None
        if not m:
            continue
        end = _close(t, m.end() - 1)
        names = [_param_name(p, False) for p in _split(t[m.end():end])] if end > 0 else []
        return (names.index(field), f) if field in names else None
    return None


def _assigned(body: str, var: str) -> tuple[str, int] | None:
    """The expression last assigned to `var` in `body` (to the end of its statement) and its offset."""
    pat = re.compile(r"(?:^|[\s(,;{])(?:(?:final|var|val|let|const|auto)\s+|[A-Z][\w.<>\[\], ?]*\s+)?" + re.escape(var)
                     + r"\s*(?::\s*[^=\n]+)?(?<![=!<>])=(?![=>])")
    ms = list(pat.finditer(body))
    if not ms:
        return None
    m = ms[-1]
    i, depth, q = m.end(), 0, ""
    while i < len(body):
        ch = body[i]
        if q:
            if body.startswith(q, i):
                i += len(q) - 1
                q = ""
        elif body.startswith(('"""', "'''"), i):
            q = body[i:i + 3]
            i += 2
        elif ch in "\"'`":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and (ch == ";" or ch == "\n" and not body[i - 1] in "(,=+.\\" and not body[i + 1:].lstrip().startswith((".", "+", "?"))):
            break
        i += 1
    return body[m.end():i], m.end()


def _cap_in(expr: str) -> str | None:
    """The bound a read states: a number, or the name / placeholder the number comes from."""
    for pat in _CAPS:
        ms = list(pat.finditer(expr))
        if not ms:
            continue
        m = ms[-1]
        rest = expr[m.end():]
        q = re.search(r"\"|'|`", rest)
        seg = rest[:q.start()] if q else rest
        if pat is _CAPS[0] and seg.count(")") > seg.count("("):
            continue        # a LIMIT inside a subquery does not bound the outer rows
        return m.group(1)
    return None


def loop_bound(root, loop: dict, state: dict | None = None) -> dict | None:
    """How many items the loop sees, when the code bounds it (module docstring); None when it does not say."""
    root, state = Path(root), state if state is not None else {}
    rel, line = str(loop.get("file") or ""), int(loop.get("line") or 0)
    text = _text(root, rel, state) if rel and line else ""
    fn = str(loop.get("function") or "").split(".")[-1]
    got = enclosing(text, line, fn) if text else None
    if not got:
        return None
    def_line, pieces, entry = got
    go = rel.endswith(".go")
    params = [_param_name(p, go) for p in pieces]
    over = str(loop.get("over") or "").strip()
    m = re.match(r"^(?:\*|\.\.\.)?\s*(?:this\.|self\.)?([A-Za-z_$][\w$]*)(?:\s*\.\s*([A-Za-z_$][\w$]*)\s*(\(\s*\))?)?", over)
    if not m:
        return None
    var, attr, call = m.group(1), m.group(2), m.group(3)
    if attr in _ITER:
        attr = call = None
    lines = text.splitlines()
    start = sum(len(x) + 1 for x in lines[:def_line - 1])
    body = text[start:sum(len(x) + 1 for x in lines[:line - 1])]

    def bound_name(name: str, where: str) -> dict | None:
        if _INT.match(name):
            return _fact(int(name), where, "assigned_limit", words=f"the read it loops over is capped at {name} ({where})")
        if name in params and not entry:
            c = _by_callers(root, rel, fn, params.index(name), name, True, state)
            if c:
                return _fact(c["value"], c["at"], "callers", words=f"capped at {c['value']}: every caller's {name} ({c['at']})")
        if _CONST.match(name):
            c = _const(root, [rel], name, state)
            if c:
                return _fact(c[0], c[1], "assigned_limit", words=f"capped at {name} = {c[0]} ({c[1]})")
        return None

    # the read whose rows the loop iterates states a bound
    for expr, pos in ((over, None), _assigned(body, var) or ("", None)):
        cap = _cap_in(expr) if expr else None
        if not cap:
            continue
        where = f"{rel}:{_line(text, start + pos) if pos is not None else line}"
        if cap[0] in "?$:%@":        # a placeholder: the one parameter of the function the call binds
            bound = [a for a in re.findall(r"[A-Za-z_]\w*", expr[expr.upper().rfind("LIMIT"):]) if a in params]
            bound = bound or [a for a in params if re.search(r"(?<![\w.])" + re.escape(a) + r"(?![\w(])", expr)]
            if len(set(bound)) != 1:
                return None
            cap = bound[0]
        return bound_name(cap, where)
    if entry or var not in params:
        return None
    i = params.index(var)
    if attr and call is not None or attr and not call and rel.endswith(".py"):
        # a field of a record parameter: what every construction of the record passes there
        rec = _record_field(root, rel, _param_type(pieces[i]), attr, state)
        if not rec:
            return None
        c = _by_callers(root, rel, _param_type(pieces[i]), rec[0], attr, False, state, new=not rel.endswith((".kt", ".py")), kw=attr)
        what = f"{_param_type(pieces[i])}.{attr}"
    elif attr:
        return None
    else:
        c = _by_callers(root, rel, fn, i, var, False, state)
        what = var
    if not c:
        return None
    return _fact(c["value"], c["at"], "callers", words=f"at most {c['value']} items: every caller passes a literal list as {what} "
                 f"({c['calls']} calls, the largest at {c['at']})")


# --------------------------------------------------------------------------- the text a regex runs on

_API_ARG = {"search": 1, "match": 1, "fullmatch": 1, "findall": 1, "finditer": 1, "split": 1, "sub": 2, "subn": 2}
_TOKENS_KW = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxTokens", "maxOutputTokens", "num_predict")
def _strips_space(node) -> bool:
    """`re.sub(r"\\s+", "", x)` or `"".join(x.split())`: no whitespace is left in the result."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    a = node.args
    if node.func.attr == "sub" and isinstance(node.func.value, ast.Name) and node.func.value.id in ("re", "regex") and len(a) >= 3:
        return isinstance(a[0], ast.Constant) and a[0].value in ("\\s+", "\\s", "\\s*", "[\\s]+") \
            and isinstance(a[1], ast.Constant) and a[1].value == ""
    return node.func.attr == "join" and isinstance(node.func.value, ast.Constant) and node.func.value.value == "" and len(a) == 1 \
        and isinstance(a[0], ast.Call) and isinstance(a[0].func, ast.Attribute) and a[0].func.attr == "split" and not a[0].args


def _py_fn(tree, line: int):
    best = None
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= line <= (n.end_lineno or n.lineno):
            if best is None or n.lineno > best.lineno:
                best = n
    return best


def _py_subject(fn, line: int, api: str, compiled: str):
    """The expression a regex call at `line` runs on (Python)."""
    for n in ast.walk(fn):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == api and n.lineno <= line <= (n.end_lineno or n.lineno)):
            continue
        module = isinstance(n.func.value, ast.Name) and n.func.value.id in ("re", "regex")
        i = _API_ARG.get(api, 1) if module else (1 if api in ("sub", "subn") else 0)
        if i < len(n.args):
            return n.args[i]
        kw = next((k.value for k in n.keywords if k.arg == "string"), None)
        if kw is not None:
            return kw
    return None


def _py_assigns(fn, name: str, before: int):
    """Assignments to `name` in `fn` before `before`, last first."""
    got = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and n.lineno < before
           and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)]
    return sorted(got, key=lambda n: -n.lineno)


def _root_name(node) -> str:
    while True:
        if isinstance(node, ast.Await):
            node = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
                and node.func.value.id in ("re", "regex") and len(node.args) > _API_ARG.get(node.func.attr, 9):
            node = node.args[_API_ARG[node.func.attr]]        # re.sub(p, r, text) is still `text`
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        elif isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Name) and node.func.id in ("str", "repr"):
            node = node.args[0]
        elif isinstance(node, ast.BoolOp):
            node = node.values[0]
        else:
            return node.id if isinstance(node, ast.Name) else ""


def _tokens_cap(call, rel: str):
    for k in call.keywords if isinstance(call, ast.Call) else []:
        if k.arg in _TOKENS_KW:
            v = k.value
            n = v.value if isinstance(v, ast.Constant) and isinstance(v.value, int) else None
            return {"tokens": n, "at": f"{rel}:{k.value.lineno}", "words": ast.unparse(v)[:80]}
    return None


def _model_call(node, rel: str):
    """The max_tokens of the model call an expression's value comes from (directly, or `.content` / `.choices[0]...` of it)."""
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            got = _tokens_cap(n, rel)
            if got:
                return got
    return None


def _origin_of(tree, fn, rel: str, node, line: int, depth: int = 0):
    """('model_output' | 'no_whitespace' | None, fact) of a subject expression, following local assignments, and the
    callers in the same module when it is a parameter."""
    if node is None or depth > 6:
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        f2 = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == node.func.id), None)
        rets = [n.value for n in ast.walk(f2) if isinstance(n, ast.Return)] if f2 else []
        if len(rets) == 1 and _strips_space(rets[0]):
            return "no_whitespace", f"{rel}:{rets[0].lineno}"
    cap = _model_call(node, rel)
    if cap:
        return "model_output", cap
    name = _root_name(node)
    if not name:
        return None
    for a in _py_assigns(fn, name, line):
        if _root_name(a.value) == name and not _model_call(a.value, rel):
            continue        # `text = text.strip()`: the same text
        return _origin_of(tree, fn, rel, a.value, a.lineno, depth + 1)
    params = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
    if name not in params or fn.decorator_list:
        return None
    i = params.index(name) - (1 if params and params[0] in ("self", "cls") else 0)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == fn.name]
    funcs = {id(c.func) for c in calls}
    if not calls or any(isinstance(n, (ast.Name, ast.Attribute)) and getattr(n, "id", getattr(n, "attr", None)) == fn.name
                        and id(n) not in funcs for n in ast.walk(tree)):
        return None         # passed around as a value: not every caller is visible
    seen = []
    for c in calls:
        arg = c.args[i] if 0 <= i < len(c.args) else next((k.value for k in c.keywords if k.arg == name), None)
        caller = _py_fn(tree, c.lineno)
        got = _origin_of(tree, caller, rel, arg, c.lineno, depth + 1) if caller is not None and arg is not None else None
        if not got or got[0] != "model_output":
            return None
        seen.append(got[1])
    return ("model_output", max(seen, key=lambda g: g["tokens"] or 0)) if seen else None


_JS_SUBJECT = (re.compile(r"([A-Za-z_$][\w$]*)\s*\??\.\s*(?:match|matchAll|replace|replaceAll|split|search)\s*\("),
               re.compile(r"\.(?:test|exec)\(\s*([A-Za-z_$][\w$]*)\s*\)"))
_LITERAL = re.compile(r"""^(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`[^`$]*`)$""", re.S)


def _settings_only(arg: str) -> bool:
    """A setting or a constant: an environment or config read, a CONSTANT, or a string literal (no request in it)."""
    from .kinds.regex import inputs
    a = arg.strip()
    if _LITERAL.match(a):
        return True
    if not re.fullmatch(r"[\w$.\[\]'\"?!()]+", a) or inputs.EXTERNAL_EXPR.search(a):
        return False
    return bool(inputs.SETTING.search(a) or _CONST.match(a.split(".")[-1].rstrip("!?")))


def _setting_origin(root: Path, rel: str, line: int, fn: str, subject: str, state: dict) -> dict | None:
    """The regex runs on a parameter of `fn` and every call of `fn` outside tests passes a setting or a constant there
    (an operator's value, sized at deploy): the fact, at the first such call; None otherwise."""
    if not fn or not subject:
        return None
    enc = enclosing(_text(root, rel, state), line, fn)
    params = [_param_name(p, False) for p in (enc[1] if enc else [])]
    if subject not in params:
        return None
    i = params.index(subject) - (1 if params[0] in ("self", "cls") and rel.endswith(".py") else 0)
    calls = _calls(root, rel, fn, state)
    if not calls or any(i >= len(args) or not _settings_only(args[i]) for _, _, args in calls):
        return None
    f, ln, args = calls[0]
    return _fact("setting", f"{f}:{ln}", "regex_subject",
                 words=f"every call of {fn} passes a setting or a constant ({args[i][:60]}, {f}:{ln}): sized at deploy, not a request's text")


def text_origin(root, f: dict) -> dict | None:
    """What the text a regex finding's call runs on is, when the code says it is not text a request sends as written:
    {value: error_text | model_output | no_whitespace | setting, at, words}; None when the code does not say."""
    from .kinds.regex import inputs
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    rx = f.get("regex") if isinstance(f.get("regex"), dict) else {}
    rel, line = str(site.get("file") or ""), int(site.get("line") or 0)
    if rel.endswith(JS) and line:
        lines = _text(Path(root), rel, {}).splitlines()
        src = lines[line - 1] if line <= len(lines) else ""
        m = next((m for p in _JS_SUBJECT for m in [p.search(src)] if m), None)
        return _setting_origin(Path(root), rel, line, str(site.get("symbol") or "").split(".")[-1], m.group(1) if m else "", {})
    if not rel.endswith(".py") or not line:
        return None
    try:
        text = (Path(root) / rel).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(text)
    except (OSError, ValueError, SyntaxError):
        return None
    fn = _py_fn(tree, line)
    node = _py_subject(fn, line, str(rx.get("api") or "search"), str(rx.get("compiled") or "")) if fn is not None else None
    if node is None:
        return None
    arg = ast.unparse(node)
    cls = inputs.classify({"arg": arg, "symbol": fn.name})
    if cls["class"] == "error_text":
        return _fact("error_text", f"{rel}:{node.lineno}", "regex_subject", words=cls["basis"])
    got = _origin_of(tree, fn, rel, node, line)
    if not got:
        return _setting_origin(Path(root), rel, line, fn.name, node.id, {}) if isinstance(node, ast.Name) else None
    kind, where = got
    if kind == "no_whitespace":
        pump = str((rx.get("family") or {}).get("pump") or "")
        if pump and not pump.strip():
            return _fact("no_whitespace", where, "regex_subject",
                         words=f"every whitespace is removed before the call ({where}), and the slow input measured is a run of whitespace")
        return None
    return _fact("model_output", where["at"], "regex_subject",
                 words=f"a model's output, capped by max_tokens={where['words']} ({where['at']})", tokens=where["tokens"])


# --------------------------------------------------------------------------- unique keys added by migrations

_SQL_UNIQUE = re.compile(r"CREATE\s+UNIQUE\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([\w\"]+)?\s*ON\s+(?:ONLY\s+)?([\w.\"`]+)\s*"
                         r"(?:USING\s+\w+\s*)?\(([^)]*)\)(\s*WHERE\s+[^;'\"`]+)?", re.I)
_SQL_UQ_CONS = re.compile(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\w.\"`]+)\s+ADD\s+CONSTRAINT\s+[\w\"]+\s+UNIQUE\s*\(([^)]*)\)", re.I)
_DJ_CONS = re.compile(r"migrations\.AddConstraint\(\s*model_name\s*=\s*['\"](\w+)['\"]", re.S)
_SEQ_ADD = re.compile(r"addIndex\(\s*['\"`](\w+)['\"`]\s*,\s*\[([^\]]*)\]\s*,\s*\{([^}]*)\}", re.S)
_LQ_IDX = re.compile(r"<createIndex\b([^>]*)>(.*?)</createIndex>", re.S | re.I)
_LQ_UQ = re.compile(r"<addUniqueConstraint\b([^>]*)/?>", re.S | re.I)


def _cols(s: str) -> list[str]:
    return [c.strip().strip('"`').split()[0].lower() for c in s.split(",") if c.strip() and re.match(r"^[\"`]?\w+[\"`]?(\s|$)", c.strip())]


def _attr(s: str, name: str) -> str:
    m = re.search(name + r"""\s*=\s*["']([^"']*)["']""", s)
    return m.group(1) if m else ""


def uniques(root, files: list[str], state: dict | None = None) -> dict[str, list[dict]]:
    """table -> [{columns, where, at, reader}] of unique keys added by migration files (module docstring)."""
    root, state = Path(root), state if state is not None else {}
    out: dict[str, list[dict]] = {}

    def add(table: str, cols: list[str], where: str, at: str, reader: str) -> None:
        if table and cols:
            out.setdefault(table.replace('"', "").replace("`", "").split(".")[-1].lower(), []).append(
                {"columns": cols, "where": " ".join(where.split())[:200] if where else "", "at": at, "reader": reader})

    for rel in files:
        t = _text(root, rel, state)
        if not t:
            continue
        low = rel.lower()
        for m in _SQL_UNIQUE.finditer(t):
            add(m.group(2), _cols(m.group(3)), re.sub(r"^\s*WHERE\s+", "", m.group(4) or "", flags=re.I).strip(), f"{rel}:{_line(t, m.start())}", "migration_sql")
        for m in _SQL_UQ_CONS.finditer(t):
            add(m.group(1), _cols(m.group(2)), "", f"{rel}:{_line(t, m.start())}", "migration_sql")
        if rel.endswith(".py") and "migrations." in t:
            app = Path(rel).parent.parent.name.lower()
            for m in _DJ_CONS.finditer(t):
                end = _close(t, t.index("(", m.start()))
                body = t[m.start():end if end > 0 else m.end() + 600]
                f = re.search(r"fields\s*=\s*[\[(]([^\])]*)[\])]", body)
                if not f or "UniqueConstraint" not in body:
                    continue
                cond = re.search(r"condition\s*=\s*(?:models\.)?Q\((.*?)\)\s*[,)]", body, re.S)
                add(f"{app}_{m.group(1).lower()}", [c.strip().strip("'\"").lower() for c in f.group(1).split(",") if c.strip()],
                    cond.group(1) if cond else "", f"{rel}:{_line(t, m.start())}", "django_migration")
        if rel.endswith(JS):
            for m in _SEQ_ADD.finditer(t):
                if re.search(r"unique\s*:\s*true", m.group(3)):
                    w = re.search(r"where\s*:\s*\{([^}]*)", m.group(3))
                    add(m.group(1), [c.strip().strip("'\"`").lower() for c in m.group(2).split(",") if c.strip()],
                        w.group(1) if w else "", f"{rel}:{_line(t, m.start())}", "sequelize")
            if "sequelize" in t.lower() or "DataTypes" in t:
                tm = re.search(r"tableName\s*:\s*['\"`](\w+)['\"`]", t)
                for m in re.finditer(r"\{\s*(?:name\s*:\s*['\"`]\w+['\"`]\s*,\s*)?unique\s*:\s*true\s*,\s*fields\s*:\s*\[([^\]]*)\]", t):
                    if tm:
                        add(tm.group(1), [c.strip().strip("'\"`").lower() for c in m.group(1).split(",") if c.strip()], "",
                            f"{rel}:{_line(t, m.start())}", "sequelize")
        if low.endswith((".xml", ".yaml", ".yml")) and ("liquibase" in t.lower() or "databaseChangeLog" in t):
            for m in _LQ_IDX.finditer(t):
                if _attr(m.group(1), "unique") == "true":
                    add(_attr(m.group(1), "tableName"), [c.lower() for c in re.findall(r"""<column\b[^>]*name\s*=\s*["'](\w+)["']""", m.group(2))],
                        "", f"{rel}:{_line(t, m.start())}", "liquibase")
            for m in _LQ_UQ.finditer(t):
                add(_attr(m.group(1), "tableName"), _cols(_attr(m.group(1), "columnNames")), "", f"{rel}:{_line(t, m.start())}", "liquibase")
    return out


def migration_files(root, state: dict | None = None, limit: int = 20000) -> list[str]:
    """Migration and schema files a key can be added in: code and SQL on a migration path, Liquibase change logs."""
    from .runsonce import RUNS_ONCE_PATH
    root = Path(root)
    out, seen = [], 0
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in _SKIP and not x.startswith("."))
        for n in sorted(names):
            seen += 1
            if seen > limit:
                return out
            rel = Path(d, n).relative_to(root).as_posix()
            if (RUNS_ONCE_PATH.search(rel) or "changelog" in n.lower()) and n.endswith((".py", ".sql", ".xml", ".yaml", ".yml") + JS) \
                    and not _TEST.search(rel):
                out.append(rel)
    return out
