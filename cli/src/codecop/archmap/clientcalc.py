"""Figures worked out in the browser: the arithmetic a block's own front-end code does on data (parsed, no model).

A block of a page (components.py) has a file and its lines. A number it shows may be made there, from response fields,
and not on the server: a share (`saved / total * 100`), a sum over rows (`rows.reduce((s, r) => s + r.cost, 0)`), a
change against a previous period (`current - previous`), a unit change (`bytes / 1024`), the first rows of a list
(`.slice(0, 5)`), the largest value a bar is scaled to (`Math.max(...rows.map(r => r.total))`). This reader records such
expressions per block, each with its line, so the line step can say how the number is calculated and cite it.

Where it looks, bounded:
- the block's own lines;
- the declarations of the same component that those lines read by name (`const pct = total ? saved / total : 0` above
  the markup), the names those are made from, three names deep, and what fills them (`sum += row.n`,
  `byKey.set(k, ..)`, `found.amount += row.amount` where `found` was looked up in a name the block reads). What a data
  call is asked for (its arguments) is not followed: that is not what its result is made from;
- the functions and components those lines call or render, in the same file or an imported project file, `depth`
  hops: a helper called with data (`share(row.cost, total)`), a component handed data (`<Bar value={row.total}
  max={max} />`), and a hook, of which only what feeds the keys the block reads (`const { total } = useCosts()`).
  A component that holds another block of the page is left to that block.

What counts: an operand must be data or made from it. Data is a prop of the component, the result of a hook or an
awaited call, a name the flow reader tracked into the block (its `fields`), the item of a loop or a callback over
such a name, the argument of a cell or format callback of a table or chart (`cell: ({ row }) =>`, `tickFormatter=`),
and a name declared or filled from any of these. Left out: arithmetic on an index, a page number, a size or a place
on the screen (`index * 20`, `(page - 1) * pageSize`, `rows.length - 1`, `x={i * step}`), string joining, the
comparison inside a sort, a clamp against a written number (`Math.max(0, x)`), a point in time divided or subtracted
for display ("5m ago"), a number scaled for a width or a height (a share that sizes a bar is kept), and a value
that is only tested after it is made (`if (sum === 0)`).

Kinds: percent, ratio, product (data times data), difference, sum, scale (data times or by a written number or a
constant), rank (the first rows), minmax, count (`.filter(..).length`, a `.length` that is shown), filter (a choice
of rows by a field; only in the block's own component). Text-level: comments, the insides of strings and markup
text are blanked and brackets matched; what it cannot follow is not recorded.
Not followed: a value the parent component worked out and handed down as a prop, class components, Angular
templates, the loop of a Vue or Svelte template, a helper reached through an object (`fmt.money(x)`), a method
handed as a callback (`rows.map(obj.toRow)`), state kept with `useState`, helpers deeper than `depth`.

Stored on the block: `client` = [{"expr", "at", "kind", "reads"}], the most telling first, at most `most` (the number
found is `client_found`); `via` names the helper or component an expression was found in when it is not the
block's own component.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

from .flow import IMPORT_NAMES, METHODS, STATUS, _split, pairs_of

KINDS = ("percent", "ratio", "product", "difference", "sum", "scale", "rank", "minmax", "count", "filter")
NUMBER_KINDS = frozenset(KINDS) - {"rank", "filter"}       # kinds that make a number; the other two choose rows
WEIGHT = {"percent": 0, "ratio": 0, "product": 0, "difference": 1, "sum": 1, "scale": 2, "rank": 2, "minmax": 3, "count": 4, "filter": 5}
MAX_EXPR = 160          # characters of an expression kept
MAX_NAMES = 60          # names followed from a block's lines to their declarations
SCRIPT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".svelte")
MARKUP = (".tsx", ".jsx", ".vue", ".svelte")

_TOK = re.compile(r"""//[^\n]*|/\*.*?\*/|'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*"|`|/|[{}]""", re.S)
_JSX = re.compile(r"(?<![\w$)\]])<(?:/?[A-Za-z][\w.\-]*|/?>)")
_HAS_TAG = re.compile(r"<[A-Za-z/>]")
_OP = re.compile(r"(?<![*/+\-<=>!&|^%])([*/+\-])(?![*/+\-=>])")
_ASSIGN = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)((?:\??\.[A-Za-z_$][\w$]*|\[[^\]\n]{0,60}\])*)\s*([+\-*/])=(?!=)")
_FILL = re.compile(r"(?m)^[ \t]*([A-Za-z_$][\w$]*)(?:\.(?:set|push|add|unshift)\(|(?:\??\.[A-Za-z_$][\w$]*|\[[^\]\n]{0,60}\])*\s+=(?![=>])\s)")
_VAR = re.compile(r"\b(?:const|let|var)\s+(?=[\[{A-Za-z_$])")
_FN = re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)?\s*(?:<[^(){}]*>)?\s*\(")
_ARROW = re.compile(r"\s*(?:(?:React\.)?(?:memo|forwardRef|useCallback|observer|with[A-Z]\w*)(?:<[^(){}]*>)?\(\s*)*(?:async\s*)?(?:<[^(){}=]*>\s*)?(?:(\()|([A-Za-z_$][\w$]*)\s*=>|(function\b))")
_THEN_ARROW = re.compile(r"\s*(?::[^=;]{0,300}?)?=>\s*")
_ARROW_ARG = re.compile(r"\s*(?:async\s*)?(?:\([^()]*(?:\([^()]*\)[^()]*)*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]{0,80})?=>")
_EACH = re.compile(r"\.(map|forEach|filter|flatMap|find|findLast|findIndex|some|every|reduce|reduceRight|sort|toSorted)\(\s*(?:async\s*)?"
                   r"(?:(\()|([A-Za-z_$][\w$]*)\s*=>|function\b[^(]*(\())")
_FOR_OF = re.compile(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+(\{[^{}]*\}|\[[^\]]*\]|[A-Za-z_$][\w$]*)\s+of\s+")
# a library's callback over rows: `sumBy(rows, r => r.n)`, `d3.max(rows, d => d.n)`
_BY = re.compile(r"(?<![\w$])(?:_\.|d3\.|R\.)?(sumBy|meanBy|maxBy|minBy|sortBy|orderBy|groupBy|countBy|keyBy|sum|mean|max|min|extent|rollup|rollups|group)\(")
# a cell or a formatter of a table or a chart is handed the data: `cell: ({ row }) =>`, `tickFormatter={(v) => v / 1000}`
_CELL = re.compile(r"\b(?:\w*[Ff]ormat\w*|render\w*|[Cc]ell|accessor\w*|valueGetter|getValue|selector)\s*[:=]\s*\{?\s*(?:async\s*)?(?:(\()|([A-Za-z_$][\w$]*)\s*=>)")
_CALL = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?:<[^<>(){}]*>)?\(")
_MAP_CALLBACK = re.compile(r"\.(?:map|flatMap)\(\s*([A-Za-z_$][\w$]*)\s*\)")
_TAG = re.compile(r"(?<![\w$)\]])<([A-Z][\w$]*)\b")
_ATTR = re.compile(r"\b([A-Za-z_$][\w$]*)=\{")
_HOOK = re.compile(r"\s*(?:await\s+)?(?:\(\s*)?(?:[\w$]+\??\.)*(use[A-Z]\w*|defineProps|\$props)\s*(?:<[^()]*>)?\(")
_AWAIT = re.compile(r"\s*\(?\s*await\b")
# hooks whose result is the state of the page, not data; what they are handed still counts (`useDeferredValue(rows)`)
_NOT_DATA_HOOK = re.compile(r"use(?:State|Reducer|Ref|Id|Callback|Memo|Transition|DeferredValue|Translations?|T|I18n|Intl|Locale|Router|Navigate|Navigation|"
                            r"Location|Pathname|Params|SearchParams|Match|Theme|ColorScheme|Media\w*|Breakpoint\w*|Window\w*|Viewport\w*|Resize\w*|Scroll\w*|"
                            r"Measure|Dimensions|Size|Toast\w*|Form\w*|Controller|Disclosure|Hover\w*|Focus\w*|Debounce\w*|Throttle\w*|Interval|Timeout|"
                            r"Virtual\w*|Spring\w*|Motion\w*|Animat\w*|Drag\w*|Drop\w*|Sortable|Floating\w*|Popper|Intersection\w*|InView|Sticky\w*|"
                            r"Mounted|IsMounted|Dispatch|Effect|LayoutEffect)$")
NOT_DATA = {"className", "children", "style", "ref", "key", "t", "locale", "theme", "id", "testId", "variant", "tone", "align"}
KEYWORD = {"return", "typeof", "case", "in", "of", "new", "await", "yield", "void", "delete", "import", "export", "default", "else", "throw", "as"}
NOT_CALLED = {"if", "for", "while", "switch", "catch", "function", "return", "typeof", "await", "super", "import", "require", "Number", "String", "Boolean",
              "BigInt", "Array", "Object", "Date", "parseInt", "parseFloat", "isNaN", "Symbol", "Promise", "Error", "Set", "Map"}
# a name that says where or how big on the screen, or which page of a list: arithmetic on it is layout, not a figure
ROOT_LAYOUT = re.compile(r"^(?:i|j|idx|index|w|h|page|pages|offset|limit|skip|cursor|size|step|steps|depth|level|indent|scale|zoom|span|col|cols|gap|radius|"
                         r"padding|margin|angle|rotation|opacity|fps)$")
ANY_LAYOUT = re.compile(r"^(?:\w*(?:Index|Idx|Width|Height|Offset|Radius|Scale|Padding|Margin|Gap)|width|height|offset|page|cursor|pageSize|pageIndex|pageCount|pageNumber|"
                        r"perPage|\w+PerPage|fontSize|iconSize|tickSize|barSize|cellSize|colSpan|rowSpan|zIndex|cx|cy|dx|dy|x1|x2|y1|y2|scroll\w+|client[XYWH]\w*|"
                        r"offset[XYWH]\w*|inner[WH]\w+|outer[WH]\w+|viewport\w*|\w*_(?:WIDTH|HEIGHT|SIZE|PX|GAP|PADDING|MARGIN|ROWS?|COLS?|LIMIT|OFFSET)|WIDTH|HEIGHT)$")
TEXTY = re.compile(r"(?i)(?:name|label|title|text|prefix|suffix|symbol|unit|id|key|path|url|href|class\w*|str|string|message|description|html)$")
NUM = re.compile(r"\(?-?\d[\d_]*(?:\.\d+)?(?:e[+-]?\d+)?n?\)?$")
CONST = re.compile(r"[A-Z][A-Z0-9_]+(?:[.\[][\w$.\[\]]*)?$")
CONT_END = ("=", "(", "[", "{", ",", "?", ":", "&&", "||", "??", "=>", ".", "+", "-", "*", "/", "<", ">", "|", "&", "!", "return", "typeof", "await", "else")
CONT_START = (".", "?", ":", "&&", "||", "??", "+", "-", "*", "/", ")", "]", "}", ",", "=", "<", ">", "|", "&")
_NULL_TEST = re.compile(r"\s*[!=]==?\s*(?:null|undefined)\b")
_TESTED = re.compile(r"\s*(?:[!=]==?|[<>]=?(?!=)|\?(?![.?])|&&|\|\|)")
_TESTING = re.compile(r"(?:[!=]==?|(?<!=)[<>]=?|!|&&|\|\||\bif\s*\()\s*$")
_WORD = re.compile(r"[A-Za-z_$][\w$]*")
_OPERAND = re.compile(r"[A-Za-z_$][\w$]*|\d[\w.]*")
_LOOKUP = re.compile(r"\s*([A-Za-z_$][\w$]*)(?:\??\.(?:get|find|at)\(|\[)")         # `const found = byKey.get(k)`: looked up in a name
_FLAG = re.compile(r"(?:is|has|can|should|show|hide|on|set|handle)[A-Z]")       # a flag or a handler; a number may be called `failed` or `pending`
# a point in time: dividing it or taking it from another is how a date is shown ("5m ago"), not a figure
TIMEY = re.compile(r"(?:now|elapsed|age|time|ts|timestamp|\w*Timestamp|startTime|endTime|\w*[Dd]ate|instant\w*|\w+At|clock\w*)$")
TEXT_CALL = re.compile(r"\.(?:toUpperCase|toLowerCase|toString|toLocaleString|toFixed|toPrecision|slice|substring|substr|charAt|trim\w*|replace\w*|join|padStart|"
                       r"padEnd|format|toISOString|toLocale\w+String|concat|repeat)\((?:[^()]|\([^()]*\))*\)$")
EITHER = re.compile(r"\(?[^?]*\?\s*-?\d[\w.]*\s*:\s*-?\d[\w.]*\s*\)?$")         # `(x >= 5 ? 1 : 0)`: one of two written numbers
# what an expression is put in: a place on the screen (dropped), a size (kept only for a share: a bar sized by data)
COORD = re.compile(r"(?:x|y|x1|x2|y1|y2|cx|cy|dx|dy|rx|ry|points|transform|viewBox|[xy][A-Z]\w*|\w+(?:X|Y|Pos|Position|Coord|Coords|Angle|Radius|Path))$")
EDGE = re.compile(r"(?:left|top|right|bottom|inset\w*)$")          # as a style property or an attribute; `const top = rows.slice(0, 5)` is rows
SIZE = re.compile(r"(?:width|height|size|style|className|class|key|id|gap|opacity|\w*(?:Width|Height|Size|Columns|Rows|Padding|Margin|Gap)|flex\w*|grid\w*|"
                  r"min[WH]\w+|max[WH]\w+|data-[\w-]+|aria-[\w-]+)$")
_TARGET = re.compile(r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]{0,80})?=(?!=)|([A-Za-z_$][\w$\-]*)\s*(?:[+\-*/]?=(?![=>])|:(?!:))")


def _field(k: str) -> bool:
    return k not in STATUS and k not in METHODS and not _FLAG.match(k)


def _names(c: str, a: int, b: int) -> set[str]:
    """The names characters a..b read: not the key of an object (`{ value: total }`) or the name of an attribute (`value={total}`)."""
    out = set()
    for mm in IDENT.finditer(c, a, b):
        e = mm.end()
        if c[e:e + 1] == "=" and c[e + 1:e + 2] in "{\"'":
            continue
        if re.match(r"\s*:(?!:)", c[e:e + 4]) and c[max(a, mm.start() - 40):mm.start()].rstrip()[-1:] in ("{", ",", "("):
            continue
        out.add(mm.group(1))
    return out
IDENT = re.compile(r"(?:(?<![\w$.])|(?<=\.\.\.))([A-Za-z_$][\w$]*)")       # a name read, a spread one too (`...rows`)


def _strip(t: str, notes: list | None = None) -> str:
    """The text with comments and the insides of strings and regex literals blanked: same length, same lines.
    `notes` is given the spans of the comments."""
    out: list[str] = []
    n = len(t)
    blank = lambda s: re.sub(r"[^\n]", " ", s)      # noqa: E731

    def template(i: int) -> int:
        while i < n:
            ch = t[i]
            if ch == "\\":
                out.append(blank(t[i:i + 2]))
                i += 2
            elif ch == "`":
                out.append(ch)
                return i + 1
            elif ch == "$" and t[i + 1:i + 2] == "{":
                out.append("${")
                i = code(i + 2, True)
            else:
                out.append(ch if ch == "\n" else " ")
                i += 1
        return n

    def code(i: int, nested: bool) -> int:
        depth = 0
        while i < n:
            mm = _TOK.search(t, i)
            if not mm:
                out.append(t[i:])
                return n
            out.append(t[i:mm.start()])
            s, at, i = mm.group(), mm.start(), mm.end()
            if s == "{":
                depth += 1
                out.append(s)
            elif s == "}":
                out.append(s)
                if nested and depth == 0:
                    return i
                depth -= 1
            elif s == "`":
                out.append(s)
                i = template(i)
            elif s == "/":
                k = at - 1
                while k >= 0 and t[k] in " \t\n":
                    k -= 1
                prev = t[k] if k >= 0 else ""
                end = -1
                if t[i:i + 1] != ">" and prev != "<" and (prev in "(,=:[!&|?{;" or re.search(r"\b(?:return|typeof)$", t[max(0, k - 6):k + 1])):
                    j, cls = i, False           # a regex literal, on one line
                    while j < n and t[j] != "\n":
                        if t[j] == "\\":
                            j += 1
                        elif t[j] == "[":
                            cls = True
                        elif t[j] == "]":
                            cls = False
                        elif t[j] == "/" and not cls:
                            end = j
                            break
                        j += 1
                if end > i:
                    out.append('"' + " " * (end - i) + '"')
                    i = end + 1
                else:
                    out.append(s)
            elif s[0] in "'\"":
                out.append(s[0] + " " * (len(s) - 2) + s[-1])
            else:
                out.append(blank(s))
                if notes is not None:
                    notes.append((at, i))
        return n
    try:
        code(0, False)
    except RecursionError:
        return t
    return "".join(out)


def _no_text(c: str) -> str:
    """Markup text blanked too: the words between a tag and the next tag, brace or bracket are not code."""
    out, last, n = [], 0, len(c)
    for mm in _JSX.finditer(c):
        if mm.start() < last:
            continue
        end, depth = mm.end(), 0
        if mm.group().endswith(">"):
            end -= 1
        else:
            stop = min(n, end + 3000)
            while end < stop:
                ch = c[end]
                depth += ch == "{"
                depth -= ch == "}"
                if depth < 0 or (ch == ">" and depth == 0 and c[end - 1] != "="):
                    break
                end += 1
            if end >= stop or depth < 0:
                continue
        j = end + 1
        while j < n and c[j] not in "<{}()[]":
            j += 1
        if c[end + 1:j].strip():
            out.append(c[last:end + 1])
            out.append(re.sub(r"[^\n]", " ", c[end + 1:j]))
            last = j
    out.append(c[last:])
    return "".join(out)


class _Fn:
    __slots__ = ("name", "start", "end", "params", "top", "body")

    def __init__(self, name, start, end, params, top, body):
        self.name, self.start, self.end, self.params, self.top, self.body = name, start, end, params, top, body


class _File:
    """One front-end file: its code with text blanked, its brackets, functions, declarations, loops and fills."""

    def __init__(self, rel: str, text: str):
        self.rel, self.text = rel, text
        self.notes: list[tuple[int, int]] = []
        c = _strip(text, self.notes)
        self.code = c = _no_text(c) if rel.endswith(MARKUP) or "</" in c else c
        self.starts = [0] + [mm.end() for mm in re.finditer(r"\n", text)]
        self.pair: dict[int, int] = {}
        self.up: dict[int, int] = {}
        stack: list[int] = []
        for mm in re.finditer(r"[()\[\]{}]", c):
            i = mm.start()
            if c[i] in "([{":
                self.up[i] = stack[-1] if stack else -1
                stack.append(i)
            elif stack:
                o = stack.pop()
                self.pair[o], self.pair[i] = i, o
        self.opens = sorted(self.up)
        self.decls: list[tuple] = []        # (start, pairs, where the initializer starts, end, it is a function, the name it was looked up in)
        self.fns: list[_Fn] = []
        seen: set[int] = set()
        for mm in _VAR.finditer(c):
            i = mm.end()
            j = self.pair.get(i, i) + 1 if c[i] in "{[" else _WORD.match(c, i).end()
            pairs, k = pairs_of(c[i:j]), j
            while k < len(c) and c[k] not in ";\n" and not (c[k] == "=" and c[k + 1:k + 2] not in "=>" and c[k - 1] not in "=!<>"):
                k = self.pair.get(k, k) + 1 if c[k] in "([{" else k + 1
            if k >= len(c) or c[k] != "=" or not pairs:
                continue
            end = self.stmt_end(k + 1)
            fn = self._arrow(pairs[0][1], mm.start(), k + 1, end, seen) if len(pairs) == 1 and not pairs[0][0] else None
            look = _LOOKUP.match(c, k + 1)
            self.decls.append((mm.start(), pairs, k + 1, end, fn is not None, look.group(1) if look else ""))
        for mm in _FN.finditer(c):
            if mm.end() - 1 not in seen and mm.group(1):
                self._function(mm.group(1), mm.start(), mm.end() - 1, None, seen)
        self.fns.sort(key=lambda f: f.start)
        self.top = {}
        for f in self.fns:
            if f.top:
                self.top.setdefault(f.name, f)
        self.loops: list[tuple] = []        # (start, end, receiver start, receiver end, method, the item's names per parameter)
        for mm in _EACH.finditer(c):
            o = mm.start() + len(mm.group(1)) + 1
            p = mm.start(2) if mm.group(2) else mm.start(4) if mm.group(4) else -1
            params = self._params(c[p + 1:self.pair.get(p, p)]) if p >= 0 else [[("", mm.group(3))]]
            self.loops.append((mm.start(), self.pair.get(o, o), self.left(mm.start()), mm.start(), mm.group(1), [[n for _, n in x] for x in params]))
        for mm in _FOR_OF.finditer(c):
            o = c.index("(", mm.start())
            close = self.pair.get(o, o)
            k = close + 1
            while k < len(c) and c[k] in " \t\n":
                k += 1
            end = self.pair.get(k, k) if c[k:k + 1] == "{" else self.stmt_end(k)
            self.loops.append((mm.start(), end, mm.end(), close, "of", [[n for _, n in pairs_of(mm.group(1))]]))
        for mm in _BY.finditer(c):
            args = self.args(mm.end() - 1)
            for a, b in args[1:]:
                am = _ARROW_ARG.match(c, a)
                if am:
                    head = c[a:am.end()].split("=>")[0].strip()
                    params = self._params(head[1:-1]) if head.startswith("(") else [[("", head)]]
                    self.loops.append((a, b, args[0][0], args[0][1], "by", [[n for _, n in x] for x in params[:1]]))
        for mm in _CELL.finditer(c):
            if mm.group(1):
                p = mm.start(1)
                close = self.pair.get(p, p)
                am = _THEN_ARROW.match(c, close + 1)
                if not am:
                    continue
                params, body = self._params(c[p + 1:close]), am.end()
            else:
                params, body = [[("", mm.group(2))]], mm.end()
            end = self.pair.get(body, body) if c[body:body + 1] in "{(" else self.stmt_end(body)
            self.loops.append((mm.start(), end, -1, -1, "cell", [[n for _, n in x] for x in params]))
        self.fills = []         # (start, root name, where the right side starts, end): `x = ..`, `x.set(..)`, `x.push(..)`, `x[k] = ..`
        for mm in _FILL.finditer(c):
            self.fills.append((mm.start(1), mm.group(1), mm.end(), self.stmt_end(mm.end()) if not mm.group().endswith("(") else self.pair.get(mm.end() - 1, mm.end())))
        self.assigns = []       # (start, root name, it has a member, operator, where the right side starts, end): `x += ..`, `x.n += ..`
        for mm in _ASSIGN.finditer(c):
            self.assigns.append((mm.start(), mm.group(1), bool(mm.group(2)), mm.group(3), mm.end(), self.stmt_end(mm.end())))
        self.imports: dict[str, tuple[str, str]] = {}       # local name -> (specifier, the name it has there or "default")
        for mm in IMPORT_NAMES.finditer(text):
            if mm.group(1):
                self.imports[mm.group(1)] = (mm.group(3), "default")
            for part in (mm.group(2) or "").split(","):
                names = re.sub(r"^\s*type\s+", "", part).split(" as ")
                if names[-1].strip():
                    self.imports[names[-1].strip()] = (mm.group(3), names[0].strip())
        dm = re.search(r"\bexport\s+default\s+(?:async\s+)?(?:function\s*\*?\s*)?([A-Za-z_$][\w$]*)", c)
        self.default = dm.group(1) if dm else ""

    # -- positions

    def shown(self, a: int, b: int) -> str:
        """Characters a..b on one line, without their comments."""
        t = self.text[a:b]
        for x, y in reversed([n for n in self.notes if a <= n[0] < b]):
            t = t[:x - a] + t[y - a:]
        return " ".join(t.split())

    def line(self, pos: int) -> int:
        return bisect_right(self.starts, pos)

    def pos(self, line: int) -> int:
        return self.starts[min(max(line, 1), len(self.starts)) - 1]

    def inside(self, a: int, b: int) -> int:
        """The innermost open bracket whose group holds characters a..b; -1 when none."""
        k = bisect_right(self.opens, a - 1) - 1
        o = self.opens[k] if k >= 0 else -1
        while o >= 0 and self.pair.get(o, len(self.code)) < b:
            o = self.up[o]
        return o

    def curly(self, pos: int) -> int:
        """How many `{` groups a position sits in."""
        o, n = self.inside(pos, pos), 0
        while o >= 0:
            n += self.code[o] == "{"
            o = self.up[o]
        return n

    def stmt_end(self, i: int) -> int:
        """The end of the statement or argument that starts at i: a `;`, a `,`, a closing bracket, or a line end where nothing goes on."""
        c, n, j = self.code, len(self.code), i
        while j < n:
            ch = c[j]
            if ch in "([{":
                j = self.pair.get(j, n - 1) + 1
                continue
            if ch in ")]};," or (ch == "\n" and self._ends(i, j)):
                break
            j += 1
        return j

    def _ends(self, a: int, j: int) -> bool:
        before = self.code[a:j].rstrip()
        after = self.code[j:j + 200].lstrip()
        return bool(before) and not before.endswith(CONT_END) and (not after.startswith(CONT_START) or after.startswith("</script"))

    def segment(self, lo: int, hi: int, a: int, b: int) -> tuple[int, int]:
        """The statement, argument or property around characters a..b inside the bracket group lo..hi."""
        c, j, s, e = self.code, lo, lo, hi
        while j < hi:
            ch = c[j]
            if ch in "([{":
                j = self.pair.get(j, hi) + 1
                continue
            if ch in ",;" or (ch == "\n" and self._ends(s, j)):
                if j < a:
                    s = j + 1
                elif j >= b:
                    e = j
                    break
            j += 1
        while s < e and c[s].isspace():
            s += 1
        while e > s and c[e - 1].isspace():
            e -= 1
        return s, e

    def left(self, p: int) -> int:
        """Where the operand that ends before p starts: a name, a number, a string or a bracket group, with its member chain and calls."""
        c, j = self.code, p - 1
        while j >= 0 and c[j] in " \t\n":
            j -= 1
        if j > 0 and c[j] == "!" and (c[j - 1].isalnum() or c[j - 1] in "_$)]"):
            j -= 1          # `total!`: said not to be null
        while j >= 0:
            ch = c[j]
            if ch in ")]":
                o = self.pair.get(j)
                if o is None:
                    break
                j = o - 1
                if j >= 0 and (c[j].isalnum() or c[j] in "_$)]"):
                    continue        # a call or an index: what is called goes with it
            elif ch.isalnum() or ch in "_$":
                while j >= 0 and (c[j].isalnum() or c[j] in "_$"):
                    j -= 1
            elif ch in "\"'`":
                j = c.rfind(ch, 0, j) - 1
                break
            else:
                break
            k = j
            while k >= 0 and c[k] in " \t\n":
                k -= 1
            if k > 0 and c[k] == "." and c[k - 1] != ".":
                k -= 1
                if c[k] in "?!":
                    k -= 1
                while k >= 0 and c[k] in " \t\n":
                    k -= 1
                j = k
                continue
            break
        s = max(j + 1, 0)
        while s < p and c[s] in " \t\n":
            s += 1
        return s

    def right(self, p: int) -> int:
        """Where the operand that starts at p ends."""
        c, n, j = self.code, len(self.code), p
        while j < n and c[j] in " \t\n":
            j += 1
        while j < n and c[j] in "-+!~":
            j += 1
        for kw in ("await ", "typeof ", "new "):
            if c.startswith(kw, j):
                j += len(kw)
        if j >= n:
            return p
        ch = c[j]
        if ch in "([":
            j = self.pair.get(j, j) + 1
        elif ch in "\"'":
            j = c.find(ch, j + 1) + 1 or j + 1
        elif ch == "`":
            k = j + 1
            while k < n and c[k] != "`":
                k = self.pair.get(k + 1, k + 1) + 1 if c.startswith("${", k) else k + 1
            j = k + 1
        else:
            mm = _OPERAND.match(c, j)
            if not mm:
                return p
            j = mm.end()
        while j < n:
            if c[j] in "([":
                j = self.pair.get(j, j) + 1
                continue
            if c[j] == "!" and c[j + 1:j + 2] in ".[":
                j += 1
                continue
            k = j
            while k < n and c[k] in " \t\n":
                k += 1
            if c.startswith("?.", k) and not c[k + 2:k + 3].isdigit():
                k += 2
            elif c[k:k + 1] == "." and c[k + 1:k + 2] != ".":
                k += 1
            else:
                break
            if c[k:k + 1] in "([":
                j = self.pair.get(k, k) + 1
                continue
            mm = _WORD.match(c, k)
            if not mm:
                break
            j = mm.end()
        return j

    def args(self, o: int) -> list[tuple[int, int]]:
        """The arguments of the bracket group that opens at o, as spans."""
        close, out, s, j = self.pair.get(o, o), [], o + 1, o + 1
        while j < close:
            if self.code[j] in "([{":
                j = self.pair.get(j, close) + 1
                continue
            if self.code[j] == ",":
                out.append((s, j))
                s = j + 1
            j += 1
        if self.code[s:close].strip():
            out.append((s, close))
        return out

    # -- functions

    def _params(self, text: str) -> list[list[tuple[str, str]]]:
        """Per parameter its (key, local name) pairs: `({ rows, total: t }, n)` -> [[(rows, rows), (total, t)], [("", n)]]."""
        out = []
        for part in _split(text):
            part = part.lstrip(". ")
            if part[:1] in "{[":
                depth, j = 0, 0
                for j, ch in enumerate(part):
                    depth += ch in "{[("
                    depth -= ch in "}])"
                    if depth == 0:
                        break
                out.append(pairs_of(part[:j + 1]))
            else:
                mm = _WORD.match(part)
                out.append([("", mm.group())] if mm else [])
        return out

    def _body(self, after: int) -> int:
        """The `{` of a function's body after its parameters: a return type may hold braces of its own (`): { a: string } {`)."""
        c, j, n = self.code, after, len(self.code)
        while j < n and j - after < 2000:
            if c[j] == "{":
                close = self.pair.get(j, j)
                if not c[close + 1:close + 40].lstrip().startswith(("{", "|", "&", "[")):
                    return j
                j = close + 1
            elif c[j] in "([":
                j = self.pair.get(j, j) + 1
            elif c[j] in ";=":
                break
            else:
                j += 1
        return -1

    def _function(self, name: str, start: int, p: int, end: int | None, seen: set) -> _Fn | None:
        close = self.pair.get(p)
        if close is None:
            return None
        body = self._body(close + 1)
        if body < 0:
            return None
        seen.add(p)
        fn = _Fn(name, start, end if end is not None else self.pair.get(body, body) + 1, self._params(self.code[p + 1:close]), self.curly(start) == 0, body)
        self.fns.append(fn)
        return fn

    def _arrow(self, name: str, start: int, init: int, end: int, seen: set) -> _Fn | None:
        """The function a declaration holds: `const f = (a, b) => ..`, `const C = memo(({ rows }) => ..)`, `const f = function (a) {..}`."""
        c = self.code
        mm = _ARROW.match(c, init)
        if not mm:
            return None
        if mm.group(3):
            fm = _FN.match(c, mm.start(3))
            return self._function(name, start, fm.end() - 1, end, seen) if fm else None
        if mm.group(1):
            p = mm.start(1)
            close = self.pair.get(p)
            am = _THEN_ARROW.match(c, close + 1) if close is not None else None
            if not am:
                return None
            params, body = self._params(c[p + 1:close]), am.end()
        else:
            params, body = [[("", mm.group(2))]], mm.end()
        fn = _Fn(name, start, end, params, self.curly(start) == 0, body)
        self.fns.append(fn)
        return fn


class _Reader:
    def __init__(self, roots: dict[str, Path], depth: int):
        self.roots, self.depth = roots, depth
        self.repos: dict = {}
        self.files: dict = {}
        self.scans: dict = {}
        self.blocks: dict = {}

    def repo(self, name: str):
        if name not in self.repos:
            from .components import _Repo
            self.repos[name] = _Repo(Path(self.roots[name]))
        return self.repos[name]

    def file(self, repo: str, rel: str) -> _File | None:
        if (repo, rel) not in self.files:
            t = self.repo(repo).text(rel) if rel.endswith(SCRIPT) else ""
            self.files[repo, rel] = _File(rel, t) if t else None
        return self.files[repo, rel]

    # -- what is data

    def taint(self, f: _File, s: int, e: int, seeds: frozenset) -> tuple[set, dict]:
        """(names that hold data anywhere in characters s..e, name -> the spans where it does: a loop's item, a callback's argument)."""
        key = ("taint", f, s, e, seeds)  # distinct files can share a path across repositories
        if key in self.scans:
            return self.scans[key]
        c, names, spans = f.code, set(seeds), defaultdict(set)

        def has(a: int, b: int) -> bool:
            for mm in IDENT.finditer(c, a, b):
                n = mm.group(1)
                if n in names or any(x <= mm.start() < y for x, y in spans.get(n, ())):
                    return True
            return False
        decls = [d for d in f.decls if s <= d[0] < e and not d[4]]
        loops = [x for x in f.loops if s <= x[0] < e]
        fills = [x for x in f.fills if s <= x[0] < e]
        inner = [fn for fn in f.fns if s < fn.start and fn.end <= e]
        calls = defaultdict(list)
        if inner:
            wanted = {fn.name for fn in inner}
            for mm in _CALL.finditer(c, s, e):
                if mm.group(1) in wanted:
                    calls[mm.group(1)].append(f.args(mm.end() - 1))
        for _ in range(3):
            for _, pairs, init, end, _, _ in decls:
                hook = _HOOK.match(c, init)
                if (hook and not _NOT_DATA_HOOK.match(hook.group(1))) or _AWAIT.match(c, init) or has(init, end):
                    names |= {n for k, n in pairs if n not in STATUS and k not in STATUS and n not in NOT_DATA and not _FLAG.match(n)}
            for a, b, rs, re_, how, params in loops:
                if how == "cell" or has(rs, re_):
                    for k, items in enumerate(params):
                        if k == 0 or (k == 1 and how in ("sort", "toSorted", "reduce", "reduceRight")):
                            for n in items:
                                spans[n].add((a, b))
            for _, root, rhs, end in fills:
                if root not in names and not _FLAG.match(root) and has(rhs, end):
                    names.add(root)
            for fn in inner:        # a function of the component that reads data gives data back; called with data, its parameters hold it
                if fn.name not in names and not _FLAG.match(fn.name) and has(fn.body, fn.end):
                    names.add(fn.name)
                for args in calls.get(fn.name, ()):
                    for k, (a, b) in enumerate(args):
                        if k < len(fn.params) and has(a, b):
                            for _, n in fn.params[k]:
                                if not _FLAG.match(n):
                                    spans[n].add((fn.start, fn.end))
        self.scans[key] = (names, spans)
        return self.scans[key]

    # -- the arithmetic of a span

    def scan(self, repo: str, f: _File, s: int, e: int, seeds: frozenset, region: tuple | None = None, want: frozenset | None = None) -> tuple[list, list]:
        """(expressions, calls to follow) of a function s..e: of all of it, of a `region` of it with the declarations that
        region reads by name, or (`want`) of what feeds the keys it returns."""
        key = (repo, f.rel, s, e, seeds, region, want)
        if key in self.scans:
            return self.scans[key]
        self.scans[key] = ([], [])
        c = f.code
        names, spans = self.taint(f, s, e, seeds)
        tainted = lambda n, p: n in names or any(x <= p < y for x, y in spans.get(n, ()))        # noqa: E731

        def has(a: int, b: int) -> bool:
            return any(tainted(mm.group(1), mm.start()) for mm in IDENT.finditer(c, a, b))
        regions: list[tuple[int, int]] = []
        read: set[str] = set()

        def source(init: int) -> bool:
            hook = _HOOK.match(c, init)
            return bool((hook and not _NOT_DATA_HOOK.match(hook.group(1))) or _AWAIT.match(c, init))
        if region is None and want is None:
            regions.append((s, e))
        else:
            todo: set[str] = set()
            if region is not None:
                regions.append(region)
                todo = _names(c, *region)
            else:           # a hook: the names behind the keys it returns
                fn = next((x for x in f.fns if x.start == s), None)
                for mm in re.finditer(r"\breturn\b\s*", c[s:e]):
                    at = s + mm.end()
                    if fn and f.inside(at, at) != fn.body:
                        continue        # a return of a callback inside it
                    if c[at:at + 1] == "{":
                        for a, b in f.args(at):
                            k = _WORD.match(c, a + len(c[a:b]) - len(c[a:b].lstrip()))
                            if "*" in want or (k and k.group() in want) or c[a:b].lstrip().startswith("..."):
                                regions.append((a, b))
                                todo |= _names(c, a, b)
                    else:
                        end = f.stmt_end(at)
                        regions.append((at, end))
                        todo |= _names(c, at, end)
            covered = lambda p: any(a <= p < b for a, b in regions)       # noqa: E731
            by_name, looked = defaultdict(list), defaultdict(set)
            for d in f.decls:
                if s <= d[0] < e:
                    for _, n in d[1]:
                        by_name[n].append(d)
                        if d[5]:
                            looked[d[5]].add(n)
            for fn in f.fns:
                if s < fn.start and fn.end <= e:
                    by_name[fn.name].append((fn.start, [], fn.start, fn.end, True, ""))
            for _ in range(3):
                nxt: set[str] = set()
                for n in sorted(todo - read):
                    if len(read) >= MAX_NAMES:
                        break
                    read.add(n)
                    held = {n} | looked.get(n, set())          # the name and what was looked up in it: `const found = byKey.get(k)`
                    spots = [(d[0], d[3], d[2]) for d in by_name.get(n, ())]
                    spots += [(x[0], x[3], -1) for x in f.fills if s <= x[0] < e and x[1] in held]
                    spots += [(x[0], x[5], -1) for x in f.assigns if s <= x[0] < e and x[1] in held]
                    for a, b, init in spots:
                        if not covered(a) and len(regions) < 3 * MAX_NAMES:
                            regions.append((a, b))
                            if init < 0 or not source(init):        # what a data call is asked for is not what its result is made from
                                nxt |= _names(c, a, b)
                todo = nxt
        sorts = [(x[0], x[1]) for x in f.loops if x[4] in ("sort", "toSorted")]
        found: dict[int, tuple[str, int, int]] = {}         # where an operator is -> (kind, start, end of its operands)

        def operand(a: int, b: int) -> dict:
            text = c[a:b].strip()
            words = _WORD.findall(text)
            either = bool(EITHER.match(text))
            return {"text": text, "data": has(a, b) and not either, "num": bool(NUM.fullmatch(text)) or either, "const": bool(CONST.fullmatch(text)),
                    "string": text[:1] in "\"'`" or text[-1:] in "\"'`" or bool(TEXT_CALL.search(text)), "length": bool(re.search(r"\.(?:length|size)$", text)),
                    "time": any(TIMEY.match(w) for w in words),
                    "layout": bool(words) and (bool(ROOT_LAYOUT.match(words[0])) or any(ANY_LAYOUT.match(w) for w in words)),
                    "texty": bool(words) and bool(TEXTY.search(words[-1]))}

        def both_dates(left: str, right: str) -> bool:
            # Two event timestamps give an interval. A timestamp against the current time is usually display formatting.
            return all(x.startswith("Date.parse(") and x.endswith(")") for x in (left, right))

        def joined(p: int, a: int, b: int) -> bool:
            """A `+` of a chain that joins strings: one of the chain's operands is a string."""
            for _ in range(6):
                k = a - 1
                while k >= 0 and c[k] in " \t\n":
                    k -= 1
                if k < 0 or c[k] != "+" or c[k - 1:k] == "+":
                    break
                a = f.left(k)
                if c[a:k].strip()[:1] in "\"'`" or c[a:k].strip()[-1:] in "\"'`":
                    return True
            for _ in range(6):
                k = b
                while k < len(c) and c[k] in " \t\n":
                    k += 1
                if c[k:k + 1] != "+" or c[k + 1:k + 2] in "+=":
                    break
                b2 = f.right(k + 1)
                if c[k + 1:b2].strip()[:1] in "\"'`":
                    return True
                b = b2
            return False
        for a, b in regions:
            for mm in _OP.finditer(c, a, b):
                p, op = mm.start(), mm.group(1)
                if p in found or any(x < p < y for x, y in sorts) or (op == "-" and c[p - 1:p].isalnum() and re.match(r"-[\w$]+(?:-[\w$]+)*=", c[p:p + 60])):
                    continue        # the comparison of a sort; the name of an attribute (`data-row-id=`)
                ls, re_ = f.left(p), f.right(p + 1)
                if ls >= p or re_ <= p + 1 or not c[ls:p].strip() or not c[p + 1:re_].strip():
                    continue
                lo, ro = operand(ls, p), operand(p + 1, re_)
                if lo["text"] in KEYWORD or lo["string"] or ro["string"] or lo["layout"] or ro["layout"]:
                    continue
                if op != "+" and (lo["time"] or ro["time"]) and not (
                    op == "-" and both_dates(lo["text"], ro["text"])
                ):
                    continue
                both = lo["data"] and ro["data"]
                fixed = lambda x: x["num"] or (x["const"] and not x["data"])       # noqa: E731
                kind = ""
                if op == "/":
                    kind = "ratio" if both or (fixed(lo) and ro["data"] and not ro["length"]) else "scale" if lo["data"] and fixed(ro) and not lo["length"] else ""
                elif op == "*":
                    one, other = (lo, ro) if lo["data"] else (ro, lo)
                    # times 100 is a percent when the number is a share by name or a `%` follows; else a unit change (to cents)
                    share = other["text"].strip("()") == "100" and (re.search(r"(?i)pct|percent|ratio|rate|fraction|portion|share(?!s)|\s/\s", one["text"]) or
                                                                    f.text[re_:re_ + 6].lstrip(" )}")[:1] == "%")
                    kind = "product" if both else "" if not one["data"] or not fixed(other) or one["length"] else "percent" if share else "scale"
                elif op == "-":
                    kind = "difference" if both or (lo["text"] in ("1", "100", "1.0") and ro["data"] and not ro["length"]) else ""
                elif both and not lo["texty"] and not ro["texty"] and not joined(p, ls, re_):
                    kind = "sum"
                if kind:
                    found[p] = (kind, ls, re_)
            for x in f.assigns:         # `total += row.cost`, `found.amount += row.amount`
                st, root, member, op, rhs, end = x
                if a <= st < b and st not in found and has(rhs, end) and not ROOT_LAYOUT.match(root) and not ANY_LAYOUT.match(root) \
                        and not TEXTY.search(root) and not re.search(r"[\"'`]", c[rhs:end]):
                    found[st] = ({"+": "sum", "-": "difference", "*": "product", "/": "ratio"}[op], st, end)
            for mm in re.finditer(r"\bMath\.(?:max|min)\(", c[a:b]):
                o = a + mm.end() - 1
                args = [(x, y, operand(x, y)) for x, y in f.args(o)]
                data = [x for x in args if x[2]["data"]]
                if any(x[2]["layout"] for x in args) or not data:
                    continue
                if any(c[x:y].lstrip().startswith("...") for x, y, _ in data) or (len(data) >= 2 and not any(x[2]["num"] for x in args)):
                    found[a + mm.start()] = ("minmax", a + mm.start(), f.pair.get(o, o) + 1)
            for mm in re.finditer(r"(?<![\w$.])(?:_\.|d3\.)?(sumBy|sum|maxBy|minBy)\(", c[a:b]):
                o = a + mm.end() - 1
                args = f.args(o)
                if args and has(*args[0]):
                    found[a + mm.start()] = ("sum" if mm.group(1).startswith("sum") else "minmax", a + mm.start(), f.pair.get(o, o) + 1)
            for mm in re.finditer(r"\.slice\(\s*0\s*,\s*([A-Za-z_$\d][\w$.]*)\s*\)", c[a:b]):       # the first rows of a list
                p = a + mm.start()
                rs = f.left(p)
                recv = c[rs:p]
                root = (_WORD.match(recv) or [""])[0] if not recv.startswith(("[", "(")) else ""
                rows = re.search(r"\.(?:filter|sort|toSorted|map|flatMap|concat|reverse)\(|^\[|\bObject\.|\bArray\.", recv) or \
                    re.match(r"\s*\.(?:map|forEach|reduce|filter|flatMap)\(", c[a + mm.end():a + mm.end() + 20]) or \
                    (root and re.search(rf"(?<![\w$.]){re.escape(root)}(?:\??\.[\w$]+)*\??\.(?:map|filter|reduce|forEach|flatMap|some|every|find)\(|\bof\s+{re.escape(root)}\b|"
                                        rf"\b{re.escape(root)}\b[^=\n]*=\s*\[", c[s:e]))
                if rows and has(rs, p) and not ROOT_LAYOUT.match(mm.group(1)) and not ANY_LAYOUT.match(mm.group(1)):
                    found[p] = ("rank", rs, a + mm.end())
            for x in f.loops:
                if x[4] != "filter" or not a <= x[0] < b or not has(x[2], x[3]):
                    continue
                o = c.index("(", x[0])
                body = c[o + 1:x[1]]
                if "=>" not in body:
                    continue
                head, test = body.split("=>", 1)
                if re.search(r"\bis\s+[\w$]", head):
                    continue        # a type guard
                for nm in list(_NULL_TEST.finditer(test)):         # a row kept because it has a value: not a choice of rows
                    at = o + 1 + len(head) + 2 + nm.start()
                    ls = f.left(at) - (o + 1 + len(head) + 2)
                    test = test[:max(ls, 0)] + " " * (nm.end() - max(ls, 0)) + test[nm.end():]
                test = re.sub(r"typeof\s+[\w$.]+\s*[!=]==?\s*\S+|!!\s*[\w$.]+|\bBoolean\([^()]*\)|[\w$.?]+\.length\s*(?:>|!==?|===?)\s*0", " ", test)
                if re.search(r"\b(?:set|update|on|handle|dispatch)[A-Z]?\w*\(\s*(?:\(?[\w$]*\)?\s*=>\s*)?$", c[max(0, x[2] - 60):x[2]]):
                    continue        # the rows left after an action (`setRows(rows.filter(..))`): not what is shown
                if any(re.search(rf"(?<![\w$.]){re.escape(n)}\b", test) for items in x[5][:1] for n in items):
                    found[x[0]] = ("filter", x[2], x[1] + 1)
            for mm in re.finditer(r"\.(?:length|size)\b(?!\s*\()", c[a:b]):
                p = a + mm.start()
                rs = f.left(p)
                recv, after = c[rs:p], c[a + mm.end():a + mm.end() + 12].lstrip()
                k = rs - 1
                while k >= 0 and c[k] in " \t\n":
                    k -= 1
                made = re.search(r"\.filter\(|\bnew Set\(", recv)       # a count of chosen rows; a bare `.length` only where it is what is shown
                shown = k >= 0 and c[k] == "{" and after[:1] == "}" and c[k - 1:k] != "{" and \
                    (c[k - 1:k] != "=" or re.search(r"\b(?:value|count|total|amount|number)=$", c[max(0, k - 12):k]))
                if has(rs, p) and (shown or (made and not _TESTED.match(after) and not _TESTING.search(c[max(0, rs - 12):rs]))) and after[:1] not in "-+*/":
                    found[p] = ("count", rs, a + mm.end())
        units: dict[tuple[int, int], list[tuple[int, str]]] = defaultdict(list)
        for p, (kind, a, b) in sorted(found.items()):
            units[self.unit(f, a, b)].append((p, kind))
        for u in sorted(units, key=lambda u: u[1] - u[0]):         # an expression inside a longer one that is kept is part of it
            outer = next((v for v in units if v != u and v[0] <= u[0] and u[1] <= v[1]), None)
            if outer:
                units[outer] += units.pop(u)
        out = []
        for (a, b), ops in units.items():
            kinds = {k for _, k in ops}
            src = c[a:b]
            if "ratio" in kinds and re.search(r"\*\s*100\b|\b100\s*\*", src):
                kinds.add("percent")
            kind = min(kinds, key=KINDS.index)
            target = _TARGET.match(src)
            name, plain = (target.group(1) or target.group(2), bool(target.group(1)) or not re.match(r"[\w$\-]+\s*:|[\w$\-]+=\{", src)) if target else ("", False)
            if name and (COORD.match(name) or (not target.group(1) and EDGE.match(name)) or
                         (kind not in ("percent", "ratio") and (SIZE.match(name) or ROOT_LAYOUT.match(name) or ANY_LAYOUT.match(name)))):
                continue        # a place on the screen; a number scaled for a width or a height
            if kind == "scale" and re.search(r"\bnew Date\(|(?<![%=])%(?![%=])", src):
                continue        # a time made into a date, or the hours and minutes of a clock
            if name and plain and self.only_tested(f, name, s, e, a, b):
                continue
            reads = []
            for mm in re.finditer(r"(?<![\w$.])([A-Za-z_$][\w$]*)((?:\??\.[A-Za-z_$][\w$]*)*)", src):
                if tainted(mm.group(1), a + mm.start()):
                    keys = [k for k in re.findall(r"[A-Za-z_$][\w$]*", mm.group(2)) if _field(k)]
                    r = ".".join([mm.group(1)] + keys[-1:])
                    if r not in reads and r != name:
                        reads.append(r)
            reads = [r for r in reads if "." in r or not any(x.startswith(r + ".") for x in reads)]
            p = min(p for p, _ in ops)
            text = f.shown(a, b)
            out.append({"expr": text if len(text) <= MAX_EXPR else text[:MAX_EXPR - 1] + "…", "file": f.rel, "line": f.line(p), "kind": kind, "reads": reads[:6]})
        calls = []
        far = lambda p: int(region is not None and not region[0] <= p < region[1])       # noqa: E731  (reached through a declaration, not the block's lines)
        used = read.union(*[_names(c, a, b) for a, b in regions])
        inner = {fn.name for fn in f.fns if s < fn.start and fn.end <= e}
        for a, b in regions:
            for mm in _MAP_CALLBACK.finditer(c, a, b):
                n = mm.group(1)
                if n not in inner and (n in f.top or n in f.imports) and has(f.left(mm.start()), mm.start()):
                    calls.append((n, "call", (0,), None, far(mm.start())))
            for mm in _CALL.finditer(c, a, b):
                n = mm.group(1)
                if n in NOT_CALLED or n in inner or (n not in f.top and n not in f.imports) or re.search(r"\bfunction\s*\*?\s*$", c[max(0, mm.start() - 12):mm.start()]):
                    continue
                args = f.args(mm.end() - 1)
                if re.match(r"use[A-Z]", n):         # a hook: only what feeds the keys read here
                    d = next((d for d in f.decls if d[2] <= mm.start() < d[3] and not c[d[2]:mm.start()].strip(" \n(")), None)
                    if d is None:
                        continue
                    if len(d[1]) == 1 and not d[1][0][0]:
                        keys = set(re.findall(rf"(?<![\w$.]){re.escape(d[1][0][1])}\??\.([A-Za-z_$][\w$]*)", "\n".join(c[x:y] for x, y in regions)))
                    else:
                        keys = {k or x for k, x in d[1] if x in used}
                    if keys:
                        calls.append((n, "hook", tuple(k for k, (x, y) in enumerate(args) if has(x, y)), frozenset(keys), far(mm.start())))
                elif any(has(x, y) for x, y in args):
                    calls.append((n, "call", tuple(k for k, (x, y) in enumerate(args) if has(x, y)), None, far(mm.start())))
            for mm in _TAG.finditer(c, a, b):
                n = mm.group(1)
                if n not in f.top and n not in f.imports:
                    continue
                end, depth = mm.end(), 0
                while end < len(c) and end - mm.end() < 3000:
                    depth += c[end] == "{"
                    depth -= c[end] == "}"
                    if c[end] == ">" and depth <= 0 and c[end - 1] != "=":
                        break
                    end += 1
                props = set()
                for pm in _ATTR.finditer(c, mm.end(), end):
                    if has(pm.end(), f.pair.get(pm.end() - 1, pm.end())) and not _FLAG.match(pm.group(1)):
                        props.add(pm.group(1))
                if re.search(r"\{\s*\.\.\.", c[mm.end():end]):
                    props.add("*")
                if props:
                    calls.append((n, "tag", tuple(sorted(props)), None, far(mm.start())))
        self.scans[key] = (out, list(dict.fromkeys(calls)))
        return self.scans[key]

    def only_tested(self, f: _File, name: str, s: int, e: int, a: int, b: int) -> bool:
        """A value that is only compared or tested after it is made (`if (sum === 0)`) is a check, not a figure that is shown."""
        uses = [mm for mm in re.finditer(rf"(?<![\w$.]){re.escape(name)}\b(?!\s*(?:[+\-*/]?=(?!=)|:))", f.code[s:e]) if not a <= s + mm.start() < b]
        return bool(uses) and all(_TESTED.match(f.code, s + mm.end()) or _TESTING.search(f.code[max(s, s + mm.start() - 12):s + mm.start()]) for mm in uses)

    def unit(self, f: _File, a: int, b: int) -> tuple[int, int]:
        """The piece of code to show for operands a..b: its statement, argument or property when that is short and holds no markup."""
        c = f.code
        best, la, lb = (a, b), a, b
        for _ in range(12):
            o = f.inside(la, lb)
            lo, hi = (o + 1, f.pair.get(o, len(c))) if o >= 0 else (0, len(c))
            x, y = f.segment(lo, hi, la, lb)
            if x > la or y < lb or len(f.shown(x, y)) > MAX_EXPR or _HAS_TAG.search(c[x:y]):
                break
            best = (x, y)
            whole = not c[lo:x].strip() and not c[y:hi].strip()
            if o < 0 or not (whole or (c[o] == "(" and _ARROW_ARG.match(c, x))):
                break
            lb = hi + 1         # the whole inside of a group: the group and what it belongs to (`name(..)`, `${..}`)
            la = o - 1 if c[o] == "{" and c[o - 1:o] == "$" else o if c[o] == "{" else f.left(lb)
        x, y = best
        pm = re.search(r"\b[A-Za-z_$][\w$\-]*=\{\s*$", c[max(0, x - 60):x])
        if pm and c[y:y + 20].lstrip()[:1] == "}":
            x, y = max(0, x - 60) + pm.start(), c.index("}", y) + 1
        return x, y

    # -- from a block to the functions it reaches

    def target(self, repo: str, f: _File, name: str) -> tuple[_File, _Fn] | None:
        """The function a called or rendered name is: one of the file, or of the project file it is imported from."""
        if name in f.top:
            return f, f.top[name]
        key = ("target", repo, f.rel, name)
        if key not in self.scans:
            self.scans[key] = self._imported(repo, f, name)
        return self.scans[key]

    def _imported(self, repo: str, f: _File, name: str) -> tuple[_File, _Fn] | None:
        spec, orig = f.imports.get(name, ("", ""))
        g = self.repo(repo).res.resolve(f.rel, spec) if spec else None
        for _ in range(3):          # through a file that only passes it on (`export { x } from './x'`)
            gf = self.file(repo, g) if g else None
            if gf is None:
                return None
            fn = gf.top.get(gf.default if orig == "default" else orig) or (gf.top.get("default") if orig == "default" else None)
            if fn:
                return gf, fn
            g = next((self.repo(repo).res.resolve(gf.rel, mm.group(2)) for mm in re.finditer(r"""\bexport\s+(?:\*|\{([^}]*)\})\s+from\s*["']([^"']+)["']""", gf.text)
                      if mm.group(1) is None or re.search(rf"\b{re.escape(orig)}\b", mm.group(1))), None)
        return None

    def reach(self, repo: str, f: _File, calls: list, depth: int, avoid: dict, seen: frozenset, far: int = 0) -> list:
        out = []
        for name, how, given, want, away in calls:
            got = self.target(repo, f, name) if depth > 0 else None
            if not got:
                continue
            gf, fn = got
            if (gf.rel, fn.start) in seen:
                continue
            la, lb = gf.line(fn.start), gf.line(fn.end)
            if any(x <= lb and y >= la for x, y in avoid.get(gf.rel, ())):
                continue        # it holds another block of the page: its arithmetic is said there
            seeds = set()
            if how == "tag":
                for key, local in (fn.params[0] if fn.params else []):
                    if "*" in given or (key or local) in given or not key and len(fn.params[0]) == 1:
                        seeds.add(local)
            else:
                for k in given:
                    if k < len(fn.params):
                        seeds |= {local for _, local in fn.params[k]}
            seeds = frozenset(n for n in seeds if not _FLAG.match(n) and n not in NOT_DATA)
            if not seeds and how != "hook":
                continue
            exprs, more = self.scan(repo, gf, fn.start, fn.end, seeds, None, want if how == "hook" else None)
            # a choice of rows inside a helper is seldom what the block shows: kept only in the block's own component
            out += [{**x, "via": name, "hop": self.depth - depth + 1, "far": far or away} for x in exprs if x["kind"] != "filter"]
            out += self.reach(repo, gf, more, depth - 1, avoid, seen | {(gf.rel, fn.start)}, far or away)
        return out

    def block(self, repo: str, rel: str, first: int, last: int, heads: frozenset, avoid: dict, value_span: list[int] | None = None) -> list | None:
        """The expressions of one block, the most telling first; None when its file is not one this reader reads."""
        f = self.file(repo, rel)
        if f is None:
            return None
        a, b = f.pos(first), f.pos(last + 1) if last < len(f.starts) else len(f.code)
        if value_span and a <= value_span[0] < value_span[1] <= b:
            a, b = value_span
        others = {rel: [x for x in avoid.get(rel, ()) if x != (first, last)], **{k: v for k, v in avoid.items() if k != rel}}
        key = (repo, rel, a, b, heads, tuple(sorted((k, tuple(v)) for k, v in others.items())))
        if key in self.blocks:
            return self.blocks[key]
        scopes = [fn for fn in f.fns if fn.top and fn.start < b and fn.end > a]
        if len(scopes) > 1:             # a block that is the whole file: its components and hooks; a helper is reached when called
            scopes = [fn for fn in scopes if re.match(r"[A-Z]|use[A-Z]", fn.name)]
        out = []
        for fn in scopes or [None]:
            s, e = (fn.start, fn.end) if fn else (0, len(f.code))
            params = {local for p in (fn.params if fn else []) for _, local in p}
            seeds = frozenset(n for n in params | set(heads) if not _FLAG.match(n) and n not in NOT_DATA)
            region = (max(a, s), min(b, e))
            exprs, calls = self.scan(repo, f, s, e, seeds, None if region == (s, e) else region)
            out += [{**x, "hop": 0} for x in exprs]
            out += self.reach(repo, f, calls, self.depth, others, frozenset({(rel, s)}))
        uniq = {}
        for x in out:
            k = (x["file"], x["line"], x["expr"])
            if k not in uniq or x["hop"] < uniq[k]["hop"]:
                uniq[k] = x
        # the most telling first: a share before a count, the block's own lines before a helper, a helper its lines call before one behind a name
        self.blocks[key] = sorted(uniq.values(), key=lambda x: (WEIGHT[x["kind"]] + 2 * x["hop"] + x.get("far", 0), x["hop"], x["file"] != rel, x["line"]))
        return self.blocks[key]


def apply(m, roots: dict[str, Path], depth: int = 2, most: int = 6, only: str = "", *, tiles_only: bool = False) -> dict:
    """`client` on every block of product.components that has a file and lines: the arithmetic its own front-end code
    does on data. `depth`: hops into the functions and components the block calls; `most`: expressions kept per block
    (the count found stays in `client_found`); `only`: a pattern on the page's id.
    `tiles_only` limits tracing to isolated value expressions, excluding surrounding display logic."""
    multi = len(m.product.get("repos") or []) > 1
    rd = _Reader(roots, depth)
    stats = {"blocks": 0, "with_arithmetic": 0, "expressions": 0, "kept": 0, "not_read": 0, "by_kind": {}}
    for pg in (m.product.get("components") or {}).get("pages") or []:
        repo = pg.get("repo") or pg["page"].split(":", 1)[-1].split("/", 1)[0]
        if repo not in roots or (only and not re.search(only, pg["page"])):
            continue
        avoid: dict[str, list] = defaultdict(list)
        for b in pg.get("blocks") or []:
            if b.get("file") and b.get("lines"):
                avoid[b["file"]].append(tuple(b["lines"]))
        for b in pg.get("blocks") or []:
            if not (b.get("file") and b.get("lines")):
                continue
            b.pop("client", None)
            b.pop("client_found", None)
            if tiles_only and not b.get("value_span"):
                continue
            heads = frozenset(re.split(r"[.?\[]", x)[0] for x in b.get("fields") or [])
            got = rd.block(repo, b["file"], b["lines"][0], b["lines"][1], heads, avoid, b.get("value_span"))
            if got is None:
                stats["not_read"] += 1
                continue
            stats["blocks"] += 1
            if got:
                b["client"] = [{"expr": x["expr"], "at": f"{repo + ':' if multi else ''}{x['file']}:{x['line']}", "kind": x["kind"], "reads": x["reads"],
                                **({"via": x["via"]} if x.get("via") else {})} for x in got[:max(most, 0)]]
                b["client_found"] = len(got)
                stats["with_arithmetic"] += 1
                stats["expressions"] += len(got)
                stats["kept"] += len(b["client"])
                for x in got:
                    stats["by_kind"][x["kind"]] = stats["by_kind"].get(x["kind"], 0) + 1
    return stats


def client_lines(b: dict) -> list[str]:
    """The block's recorded arithmetic as lines to show: `kind: expression  [file:line]`, with the helper it was found in."""
    return [f"{x['kind']}: {x['expr']}  [{x['at']}]" + (f" (in {x['via']})" if x.get("via") else "") for x in b.get("client") or []]


def calculated(b: dict) -> bool:
    """The block's own code makes a number from data: not a choice of rows alone (a filter, the first rows), and not only
    a unit change inside a helper (a formatter that turns cents into units says nothing about the block)."""
    return any(x["kind"] in NUMBER_KINDS and not (x["kind"] == "scale" and x.get("via")) for x in b.get("client") or [])
