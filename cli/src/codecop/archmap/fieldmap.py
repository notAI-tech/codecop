"""Which value fills which field of a route's response: the object a handler returns followed back to the values the
map already holds (parsed, no model). Text-level and bounded; what it cannot follow stays unknown, never guessed.

A route's own files are its handler's file (in Go, its package's folder), the files of the functions on its paths and
the files of its values. In them:
- the response object is the object literal the handler returns (`return { key: expr, shorthand }`, `res.json({..})`,
  `WriteJSON(w, code, ..)`, a dict, the keyword arguments of a model `Model(field=expr)`, a struct literal
  `Type { field: expr }` / `Type{Field: expr}`, `json!({..})`), looked for through wrappers (`Ok(Json(..))`,
  `jsonify(..)`), a returned local (its declaration, `name.field = expr` and `name.field.push(..)` after it, what is
  pushed into it), a spread of a local object, a closure's result (`rows.map(r => ({..}))`), the branches of an `if` /
  `match` / `a ? b : c`, and a returned call: the object that function returns, `depth` functions deep. A call of none
  of the route's functions around the real one (a timer, a cache) hands its arguments on. A handler that declares its
  response type (`-> Json<Type>`, `-> Type`, `response_model=Type`) also gets every literal of that type in the
  route's own files, and what is handed to a variant of it (`Type::Page(value)`);
- a field that is itself such an object gives its fields as `parent.child`, `depth` levels down; `at` is where the
  field is filled (the line of its entry, or of the statement that sets it after an empty placeholder);
- `values` of a field are the route's values (never another route's) with evidence, each kept with how it was found:
  (1) a value on the lines of the field's own expression; (2) a value inside a function the expression calls (when
  that function holds none, inside the functions it calls, `depth` calls deep); when the expression is a local
  (`totals`, `rows.filter(..)`), the same for the statements that declare or fill it; when it is a field of a local
  (`report.totals`), the same for that field of the object the local holds; when it is a parameter, the same for
  what each followed call passed; (3) a value named exactly `Type.field` for a typed literal; (4) a column read by
  name: the statements above read `row.amount`, and what `row` was made from holds a value that is the column
  `amount` of a statement; (5) what was put in an accumulator it reads (below). A count, a sum or a flag of a local
  (`rows.len()`, `!!rows[n]`) is not the local. An object with no value of its own takes those of its fields;
- an accumulator is an object whose fields one piece of code fills and another reads: `self.total += row.cost`,
  `acc.by_day.entry(day).or_default().tokens += r.tokens`, `out.rows.push(Row { .. })`, a builder's setter, a
  reducer's `add(&mut self, row)`, a rollup filled in a loop and read by `rollup.finish()`. When a statement that
  is followed reads `x.f` and the code says the type of `x` (`self` / `this` / a Go receiver in a method; a
  declaration or a parameter with its type written; a constructor or a literal of the type; a call of a function
  whose head says what it returns; `&mut` of such a name, either branch of an `if`, its place in a written-out list
  of tuples; a name declared from a field whose declaration names one type), the statements of the route's own
  paths that put something in `f` of that type are followed too: `x.f = e`, `x.f += e`, `x.f[k] = e`,
  `x.f.entry(k).or_default().n += e`; `x.f.push(e)` and `x.f.add(e)` as statements of their own; `&mut x.f`
  handed to a call; the same through a name declared from it (`let slot = x.f.entry(k).or_default(); slot.n += e`,
  `if let Some(e) = x.f.get_mut(k) { e.add(v) }`). Of a chain `x.stats.total` it is the last field that something
  is put in. A method called on such a name (`acc.finish()`, `acc.totals.sum()`, `self.by_day.entry(day)
  .or_default().add(e)`) is the method of that type, whatever it is called, and the fields of itself that the
  method reads are followed the same way. What was put in is read further than other code: its parameters lead to
  every call on the route's paths (the functions the handler reaches by the calls this reader follows), and a call
  (`Item::from_row(row)`) to what that function returns, a statement at a time, `depth` calls deep, so the chain
  reaches the columns the rows were read with and the arithmetic on them. A write through a name is counted in a
  method of the type or in a function on the route's paths; at most `fan` writes of one field are followed.
  An object literal filled on its name (`acc.total += r.cost`, `acc["total"] += ..`, `acc.by_day[k] = ..`, also the
  object a `reduce` starts from, filled on the closure's first name) is read as the fields of that literal.
  `written`: where the fields behind a response field were filled;
- `inputs` are apart: the values behind the names those statements read (the arguments of a call, what a loop runs
  over, what a caller passed, what was put in the accumulators they read), followed by name inside each function,
  `names` statements far, nearest first. They are what the field was made from, not the field's own calculation:
  on a long function that builds a whole response the list comes close to everything the function reads.
  `values` and `inputs` are to be shown together, values first: a field that resolves to exactly one value may hold
  only the last step of its calculation (the final pick or rounding), with the rest of the chain in `inputs`.
A call is followed only to one function: named so in the caller's file, in the file or folder its path names
(`totals::build(`, `pkg.Build(`), in the type it names (`Type::build(`), in the module the file imports it from, the
only function so named in the route's own files, or of several the one whose type the caller's file names. Field
names are compared without case and underscores, so a serializer's camelCase needs no reading.

Not followed: an explicit rename on a field (`#[serde(rename = "..")]`, a json tag, an alias) when it changes the
words; a response built by a derive or a framework serializer from a stored row, or by a literal in a file outside
the route's own files (a mapper); a function reached only through a trait object, an interface, an alias of a module
(`use x as y`) or a callback kept in a field; which element of a tuple a name is; scopes beyond a block, a loop, an
arm and a closure. A block field that names several different nested fields (`rows.total` and `days.total`) is left
unknown. Of accumulators: a type is known by its name alone (two types of one name in the route's own files are one;
a container and what it holds are one; of `for (key, row) in &self.rows` both names are rows); a field filled by a
macro, through a trait object or a callback; an accumulator handed to a function in a file that is not one of the
route's own (it holds none of its values or path functions); a pick between two accumulators by `a ? b : c` or
`b if a else c`; a name whose type is written nowhere (an untyped parameter is typed by what followed calls pass).
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import Path

from .flow import IMPORT_NAMES

LANG = {".rs": "rs", ".go": "go", ".py": "py", ".ts": "js", ".tsx": "js", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js"}
QUOTED = {      # strings and comments of a language: brackets and separators inside them are not structure
    "rs": r'r(#*)"[\s\S]*?"\1|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\\n])\'|//[^\n]*|/\*[\s\S]*?\*/',
    "go": r'`[^`]*`|"(?:\\[\s\S]|[^"\\\n])*"|\'(?:\\[\s\S]|[^\'\\\n])+\'|//[^\n]*|/\*[\s\S]*?\*/',
    "js": r'`(?:\\[\s\S]|[^`\\])*`|"(?:\\[\s\S]|[^"\\\n])*"|\'(?:\\[\s\S]|[^\'\\\n])*\'|//[^\n]*|/\*[\s\S]*?\*/',
    "py": r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:\\[\s\S]|[^"\\\n])*"|\'(?:\\[\s\S]|[^\'\\\n])*\'|#[^\n]*',
}
WORD = r"[A-Za-z_$][\w$]*"
LOW = r"[a-z_$][\w$]*"          # a local, a parameter, a function: not a type
TURBO = r"(?:::<[^;(){}]*?>\s*)?"       # `collect::<Vec<_>>()`
KEYWORDS = {"if", "for", "while", "match", "return", "switch", "catch", "function", "fn", "loop", "async", "await", "else", "let", "const",
            "var", "mut", "in", "of", "as", "new", "typeof", "move", "ref", "true", "false", "null", "undefined", "self", "this", "super",
            "crate", "def", "func", "range", "with", "not", "and", "or", "is", "lambda", "yield", "try", "pub", "use", "impl", "where",
            "elif", "pass", "break", "continue", "defer", "go", "select", "case", "default", "type", "struct", "enum", "from", "import"}
COMMON = {"map", "filter", "find", "get", "set", "new", "from", "into", "iter", "len", "push", "insert", "collect", "clone", "unwrap",
          "default", "then", "catch", "forEach", "reduce", "some", "every", "sort", "join", "keys", "values", "entries", "items",
          "append", "extend", "add", "update", "contains", "includes", "slice", "min", "max", "sum", "count", "all", "any", "parse"}
KEEPS = {"clone", "iter", "into_iter", "iter_mut", "as_ref", "as_deref", "as_mut", "to_vec", "to_owned", "unwrap", "unwrap_or_default", "expect",
         "cloned", "copied", "collect", "into", "borrow", "values", "as_slice", "filter", "slice", "rev", "take", "skip", "sort", "sorted",
         "reverse", "await"}       # the same rows after it
NOT_A_TYPE = {"Result", "Json", "Option", "Vec", "Box", "Arc", "Rc", "Response", "IntoResponse", "Self", "List", "Optional", "Dict", "Any",
              "Union", "JSONResponse", "Annotated", "Sequence", "Promise", "HttpResponse", "Responder", "Value", "String", "StatusCode"}
WRAP = re.compile(rf"(?:{WORD}\s*(?:::|\.)\s*)*(?:Ok|Some|Json|new|jsonify|JSONResponse|Response|json|send|JSON|IndentedJSON|PureJSON|Encode|"
                  rf"resolve|all|from|jsonable_encoder|HttpResponse|ok|json!)\s*\(")
LEAD = re.compile(r"\s*(?:(?:return|await|yield|mut)\b|&|\*(?!\*))")
TAIL = re.compile(r"(?:\?|;|,|\.await|\.(?:into|clone|to_owned|to_vec|unwrap|unwrap_or_default|collect|await|json|dict|model_dump)\s*(?:::<[^()]*>)?\(\)|"
                  r"\s+as\s+[\w.<>\[\]]+|\s)$")
CALL = re.compile(rf"(?<![\w$])((?:{WORD}\s*(?:::|\?\.|\.)\s*)*)({WORD})\s*{TURBO}\(")
CALL_END = re.compile(rf"((?:{WORD}\s*(?:::|\?\.|\.)\s*)*)({WORD})\s*{TURBO}$")        # the call whose arguments open where this ends
FIELD = re.compile(rf"\s*\??\.\s*({WORD})(?![\w$])(?!\s*{TURBO}\()")        # `.rows` read off a name, not a method called on it
READ = re.compile(rf"(?<![\w$.])({LOW})((?:\s*\??\.\s*{WORD}(?![\w$])(?!\s*{TURBO}\())+)")      # `row.amount`, `row.user.email`
STEP = re.compile(rf"\s*\??\.\s*({WORD})\s*{TURBO}|\s*\?(?!\?)")
LOCAL = re.compile(rf"({LOW})(?![\w$])(?!\s*(?:\(|::|!|\{{))")
IDENT = re.compile(rf"(?<![\w$.]){WORD}")
NAME = re.compile(rf"(?<![\w$.])({LOW})(?![\w$])(?!\s*(?:::|!\())")
FOLDS = re.compile(r"\.\s*(?:reduce|fold|sum|count|len|length|size|some|every|any|all|join|includes|contains|is_empty|min|max|position|indexOf)\b")
PUSH = re.compile(r"\s*\.\s*(?:push|append|add|extend|unshift|push_back)\s*\(")
SET = re.compile(rf"(?:\.\s*({WORD})|\[\s*[\"']([\w$-]+)[\"']\s*\])(?:\s*\.\s*{WORD}|\[[^\]]*\])*\s*(?:[-+*/%|&^]|<<|>>|\?\?|\|\||&&)?\s*$")       # `out.field =`, `out["field"] +=`, `out.field[k] =`
ADDS = re.compile(rf"\s*\.\s*({WORD})\s*\.\s*(?:push|append|add|extend|unshift|push_back|insert)\s*\(")       # `out.field.push(..)`
EMPTY = re.compile(r"(?:vec!\s*\[\s*\]|None|null|undefined|nil|\[\s*\]|\{\s*\}|(?:\w+::)*(?:new|default)\(\)|0|false|\"\"|'')$")       # a field's placeholder before it is filled
LETS = re.compile(r"\blet\s+(?:mut\s+)?([^=;]+?)\s*=(?!=)")        # each `let PAT =` of `if let .. && let ..`
DECLARED = re.compile(rf"(?:(?:let|const|var)\s+(?:mut\s+)?)?({WORD})\s*(?::[^=]*)?:?=\s*[\w:.&\s]*$")
DECL = re.compile(r"(?:let|const|var|if\s+let|while\s+let|for)\b")
CLOSURE = re.compile(rf"\|([^|\n]*)\||(?:\(([^()]*)\)|({LOW}))\s*=>|\bfor\s+([\w\s,()*]+?)\s+in\b|\blambda\s+([\w\s,*]+):")      # the names a closure or a comprehension binds
MUT = re.compile(rf"&mut\s+({WORD})")
FILLS = re.compile(rf"({WORD})(?:\??\.{WORD}|\[[^\]]*\])*\??\.{WORD}\s*\(")        # `x.push(..)`, `x.totals.add(..)` at the start of a statement
RESULT = re.compile(r"=>\s*|\|[^|\n]*\|\s*(?:->\s*[\w<>:, ]+\s*)?|\basync\s+(?:move\s+)?(?=\{)|\blambda[^:\n]*:\s*")        # where a closure's result starts
CLOSURE_OPEN = re.compile(r"(?:=>|\||\basync|\bmove|\bfunction\s*[\w$]*\s*\([^()]*\))\s*$")
HEAD = re.compile(r"(?:\}\s*)?(?:else\s+)?(?:for|while|if|match|loop|switch|try|with|elif|else|unsafe)\b")
LOOP = re.compile(r"\b(?:for|while|match|switch|let)\b|=>\s*$|\|\s*$|\b(?:async|move)\s*$")
NEXT_LINE = re.compile(r"[ \t]*\n\s*(?![.?)\],;:]|else\b|catch\b|finally\b|as\b)")
RS_LIT = re.compile(rf"(?:{WORD}\s*::\s*)*([A-Z]\w*)\s*(?:::<[^{{}}();]*>\s*)?\{{")
GO_LIT = re.compile(r"&?\s*(?:map\[[\w.*]+\](?:interface\s*\{\s*\}|[\w.*\[\]]+)|(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*))\s*\{")
PY_LIT = re.compile(r"((?:[A-Za-z_]\w*\.)*(?:[A-Z]\w*|dict))\s*\(")
ENTRY = re.compile(rf"\s*(?:(\.\.\.?|\*\*)\s*|(?:pub\s+)?[\"']?([A-Za-z_$][\w$-]*)[\"']?\s*(?::(?!:)|=(?![=>]))\s*|({WORD})\s*$)")
RESPOND = re.compile(rf"(?<![\w$])(?:(?:{WORD}(?:\([^()]*\))?\s*\.\s*)+(?:json|send|JSON|IndentedJSON|PureJSON|Encode)|"
                     rf"(?:{WORD}\s*\.\s*)*(?:[Ww]rite|[Ss]end|[Rr]espond|[Rr]ender|[Rr]eply)_?(?:JSON|Json|json))\s*\(")       # `res.json(x)`, `WriteJSON(w, 200, x)`
NOT_SITE = re.compile(r"(?:->|\b(?:struct|enum|impl|for|trait|type|class|union|mod|where)\b|[:\]])\s*(?:<[^<>]*>\s*)?$")
SELF = re.compile(r"&?\s*(?:'\w+\s+)?(?:mut\s+)?self\b|this\b")
ASSIGN = re.compile(r"\s*(?:[-+*/%|&^]|<<|>>|\?\?|\|\||&&)?=(?![=>])")       # `=`, `+=`, `??=` after what is written to
COUNTS = re.compile(r"\s*\??\.\s*(?:len|length|size|count|is_empty|isEmpty)\b")      # how many there are, not what they are
MADE = re.compile(rf"(?:new\s+)?((?:{WORD}\s*(?:::|\.)\s*)*{WORD})\s*(?:::<[^{{}}();]*>\s*)?[({{]")       # `Type::new(`, `Type {`, `new Type(`, `pkg.Type{`
BORROWED = re.compile(rf"&\s*(?:mut\s+)?({LOW})(?![\w$])(?!\s*[.(\[:])")      # `&mut acc`: the local itself, not a field of it
BARE = re.compile(r"\b(?:var|let)\s+(?:mut\s+)?([\w$]+)\s*:?([^=;\n]*)[;\n]")        # `var acc Totals`, `let acc: Totals;`
REDUCER = re.compile(r"\.\s*(?:reduce|reduceRight|fold|inject)\s*$")
TYPE_DECL = {"rs": r"\b(?:struct|union)\s+(\w+)[^{;()]*\{", "go": r"\btype\s+(\w+)\s+struct\s*\{",
             "js": r"\b(?:class|interface)\s+([\w$]+)[^{;()]*\{|\btype\s+([\w$]+)\s*(?:<[^=;]*>)?\s*=\s*\{"}


def norm(name: str) -> str:
    """A field name as compared: `available_dimensions`, `availableDimensions` and `AvailableDimensions` are one."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


class _Fn:
    """One function of a file: `a` where its head starts, `body` where its body starts, `b` where it ends."""
    __slots__ = ("f", "name", "qual", "a", "body", "b")

    def __init__(self, f, name, qual, a, body, b):
        self.f, self.name, self.qual, self.a, self.body, self.b = f, name, qual, a, body, b


class _File:
    """One source file with its strings and comments taken out of the structure, its brackets paired, its functions."""

    def __init__(self, key: tuple[str, str], text: str):
        self.key, self.lang = key, LANG.get(Path(key[1]).suffix, "")
        self.stem, self.dir = Path(key[1]).stem, Path(key[1]).parent.name
        self.imports = {}       # name -> the last part of the module it is imported from
        for mm in IMPORT_NAMES.finditer(text) if self.lang == "js" else ():
            for n in [mm.group(1)] + [x.split(" as ")[-1].strip() for x in (mm.group(2) or "").split(",")]:
                if n:
                    self.imports[n] = mm.group(3).rstrip("/").split("/")[-1]
        for mm in re.finditer(r"(?m)^\s*from\s+([\w.]+)\s+import\s+\(?([^\n)]+)", text) if self.lang == "py" else ():
            for n in mm.group(2).split(","):
                self.imports[n.split(" as ")[-1].strip()] = mm.group(1).split(".")[-1]

        def quiet(mm):
            s = mm.group(0)
            return re.sub(r"[^\n]", " ", s) if s[0] in "/#" else re.sub(r"[()\[\]{};,=<>|&:?]", " ", s)
        self.t = t = re.sub(QUOTED[self.lang], quiet, text) if self.lang else text
        self.nl = [mm.start() for mm in re.finditer(r"\n", t)]
        self.close, self.parent, stack = {}, {}, []
        for mm in re.finditer(r"[()\[\]{}]", t):
            if mm.group(0) in "([{":
                self.parent[mm.start()] = stack[-1] if stack else -1
                stack.append(mm.start())
            elif stack:
                self.close[stack.pop()] = mm.start()
        self.open = {c: o for o, c in self.close.items()}
        self.opens = sorted(self.close)
        self.fns = sorted(_functions(self), key=lambda g: g.a) if self.lang else []
        self.types = set(re.findall(r"(?<![\w$])[A-Z]\w*", t))

    def line(self, pos: int) -> int:
        return bisect_left(self.nl, pos) + 1

    def start(self, line: int) -> int:
        return self.nl[line - 2] + 1 if 1 < line <= len(self.nl) + 1 else 0

    def around(self, pos: int) -> int:
        """The bracket that encloses a position (-1: none)."""
        k = bisect_right(self.opens, pos - 1) - 1
        o = self.opens[k] if k >= 0 else -1
        while o != -1 and self.close[o] < pos:
            o = self.parent[o]
        return o

    def fn_at(self, pos: int):
        inner = [g for g in self.fns if g.a <= pos < g.b]
        return max(inner, key=lambda g: g.a) if inner else None

    def block_end(self, pos: int, indent: int) -> int:
        """Python: where the block that starts after `pos` and is indented deeper than `indent` ends."""
        end = pos
        for mm in re.finditer(r"\n([ \t]*)(\S)", self.t[pos:]):
            if len(mm.group(1).expandtabs(4)) <= indent:
                break
            end = pos + mm.end()
        nxt = self.t.find("\n", end)
        return nxt if nxt != -1 else len(self.t)


def _body(f: _File, c: int):
    """(start, end) of a function's body, from the bracket that closes its parameters; None when it has none."""
    t, j = f.t, c + 1
    if f.lang == "py":
        while j < len(t) and t[j] != ":":
            j = f.close.get(j, j) + 1 if t[j] in "([{" else j + 1
        line = t[t.rfind("\n", 0, c) + 1:c]
        return j + 1, f.block_end(j + 1, len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip()))
    while j < len(t):
        ch = t[j]
        if ch == "{":
            if (f.lang == "js" and t[max(0, j - 80):j].rstrip()[-1:] in ":<,|&(") or j not in f.close:      # a type written as an object
                j = f.close.get(j, j) + 1
                continue
            return j + 1, f.close[j]
        if ch in "([":
            j = f.close.get(j, j) + 1
        elif ch == "=" and t[j + 1:j + 2] == ">":       # an arrow: a block, or one expression
            k = j + 2 + len(t[j + 2:]) - len(t[j + 2:].lstrip())
            return (k + 1, f.close[k]) if t[k:k + 1] == "{" and k in f.close else (k, _stmt(f, k, k, len(t))[1])
        elif ch in ";}" or (ch == "=" and f.lang != "rs"):
            return None
        else:
            j += 1
    return None


def _functions(f: _File) -> list[_Fn]:
    t, out = f.t, []
    owners = []         # (start, end, type) of an impl block or a class
    if f.lang == "rs":
        for mm in re.finditer(r"(?m)^[ \t]*(?:unsafe\s+)?impl\b([^{;]*)\{", t):
            names = re.findall(r"(?<![\w:])([A-Z]\w*)", mm.group(1).split(" for ")[-1])
            if names and mm.end() - 1 in f.close:
                owners.append((mm.end(), f.close[mm.end() - 1], names[0]))
        heads = [(mm.start(), mm.group(1), t.find("(", mm.end()), None) for mm in re.finditer(r"\bfn\s+([A-Za-z_]\w*)", t)]
    elif f.lang == "go":
        heads = [(mm.start(), mm.group(2), mm.end() - 1, mm.group(1) or "") for mm in
                 re.finditer(r"(?m)^func\s*(?:\(\s*\w*\s*\*?\s*([A-Za-z_]\w*)[^)]*\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)?\(", t)]
    elif f.lang == "py":
        for mm in re.finditer(r"(?m)^([ \t]*)class[ \t]+(\w+)[^\n]*", t):
            owners.append((mm.end(), f.block_end(mm.end(), len(mm.group(1).expandtabs(4))), mm.group(2)))
        heads = [(mm.start(2), mm.group(3), mm.end() - 1, None) for mm in re.finditer(r"(?m)^([ \t]*)((?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)[ \t]*\()", t)]
    else:
        owners = [(mm.end(), f.close[mm.end() - 1], mm.group(1)) for mm in re.finditer(rf"\bclass\s+({WORD})[^{{;()]*\{{", t) if mm.end() - 1 in f.close]
        heads = [(mm.start(), mm.group(1), mm.end() - 1, None) for mm in re.finditer(rf"\bfunction\s*\*?\s*({WORD})\s*(?:<[^<>()]*>\s*)?\(", t)]
        for mm in re.finditer(rf"(?m)^[ \t]+(?:(?:public|private|protected|static|async|override)\s+)*({WORD})\s*(?:<[^<>()]*>\s*)?\(", t):
            c = f.close.get(mm.end() - 1)       # a method: `name(..) {` or `name(..): Type {`
            if c and mm.group(1) not in KEYWORDS and re.match(r"\s*(?::[^{;=]{0,200})?\{", t[c + 1:c + 240]):
                heads.append((mm.start(1), mm.group(1), mm.end() - 1, None))
        for mm in re.finditer(rf"\b(?:const|let|var)\s+({WORD})\s*(?::[^=;\n]{{0,200}}?)?=\s*(?:async\s+)?(?=\(|{WORD}\s*=>|function\b)", t):
            p = t.find("(", mm.end()) if t.startswith("function", mm.end()) else mm.end()
            one = re.match(rf"{WORD}\s*(?==>)", t[p:p + 80])        # `x => ..`: one bare parameter
            got = _body(f, p + one.end() - 1) if one else None
            if got:
                out.append(_Fn(f, mm.group(1), "", mm.start(), got[0], got[1]))
            elif t[p:p + 1] == "(":
                heads.append((mm.start(), mm.group(1), p, None))
    for a, name, p, qual in heads:
        c = f.close.get(p)
        got = _body(f, c) if c else None
        if got:
            out.append(_Fn(f, name, qual if qual is not None else next((n for x, y, n in reversed(owners) if x <= a < y), ""), a, got[0], got[1]))
    return out


def _stmt(f: _File, i: int, lo: int, hi: int) -> tuple[int, int]:
    """(start, end) of the statement around position i, inside lo..hi. A statement ends at `;`, at a `,` or a block's
    `{` `}` it sits between, at a line end where the language ends statements there; brackets inside are stepped over,
    and a position inside call arguments or a pattern in brackets belongs to the statement around them."""
    t, lines, commas = f.t, f.lang != "rs", f.lang in ("rs", "js")
    o = f.around(i)
    while o >= lo and t[o] in "([":
        i, o = o, f.parent[o]
    a = i
    while a > lo:
        c = t[a - 1]
        if c in ")]}":
            o = f.open.get(a - 1)
            if o is None or o < lo or (c == "}" and a < i and NEXT_LINE.match(t, a)):
                break
            a = o
        elif c in "{;([" or (c == "," and commas) or (c == "\n" and lines and not _goes_on(t, a - 1, f.lang)):
            break
        else:
            a -= 1
    while a < i and t[a].isspace():
        a += 1
    b, head = i, HEAD.match(t, a) is not None
    while b < hi:
        c = t[b]
        if c in "([{":
            if c == "{" and head:
                break       # a loop or a condition: its head only
            b = f.close.get(b, b) + 1
            if c == "{" and NEXT_LINE.match(t, b):
                break
        elif c in ")]};" or (c == "," and commas) or (c == ":" and f.lang == "py" and head) or (c == "\n" and lines and not _goes_on(t, b, f.lang)):
            break
        else:
            b += 1
    return a, b


def _goes_on(t: str, nl: int, lang: str = "") -> bool:
    """Does the statement run on over the line end at `nl`? (In Python a line that ends with `:` opens a block.)"""
    before = t[max(0, nl - 60):nl].rstrip()
    after = t[nl + 1:nl + 80].lstrip()
    if lang == "py" and (before.endswith(":") or after[:1] == ":"):
        return False
    return before.endswith(("(", "[", "{", ",", "=", "+", "-", "*", "/", "|", "&", "?", ":", ".", "=>", "\\")) or \
        (after[:1] in ".?:)]}|&*/" and not after.startswith(("...", "/*", "//")))


def _lhs(s: str, lang: str) -> int:
    """Where the left side of a statement ends: its first assignment, a loop's `in` / `of`, an arm's or an arrow's `=>`."""
    if re.match(r"for\b", s) and lang != "go":
        mm = re.search(r"\b(?:in|of)\b", s)
        return mm.start() if mm else -1
    depth = 0
    for k, ch in enumerate(s):
        depth += (ch in "([{") - (ch in ")]}")
        if ch == "=" and depth == 0 and s[k - 1:k] not in ("=", "!", "<", ">") and s[k + 1:k + 2] != "=":
            return k
    return -1


class _Reader:
    """The routes of one map read against the source. Files and their functions are kept across routes; what is said
    of a function (its values, what it returns) is per route, as only that route's values and files count."""

    def __init__(self, m, roots: dict[str, Path], depth: int = 3, names: int = 600, fan: int = 40):
        self.m, self.roots, self.depth, self.names, self.fan = m, {k: Path(v) for k, v in roots.items()}, depth, names, fan
        self.multi = len(m.product.get("repos") or []) > 1
        self.files: dict[tuple[str, str], _File | None] = {}
        self.units: dict[str, set[str]] = defaultdict(set)      # route -> the functions on its paths
        for l in m.links:
            if isinstance(l.get("through"), list) and str(l.get("from") or "").startswith("entry:"):
                self.units[l["from"]].update(l["through"])
        self.routes: dict[str, dict] = {}
        self.found: dict[str, bool] = {}
        self.kept: dict = {}        # what a function's own text says, whatever the route

    # ---- places
    def place(self, at: str):
        """(repo, file, first line, last line) of an `at`, as summarize._code_lines reads it."""
        mm = re.fullmatch(r"(?:([^:]+):)?(.+?):(\d+)(?:-(\d+))?", at or "")
        if not mm:
            return None
        repo = mm.group(1) if self.multi and mm.group(1) in self.roots else next(iter(self.roots)) if len(self.roots) == 1 and not self.multi else mm.group(1)
        rel = mm.group(2) if self.multi or mm.group(1) is None else f"{mm.group(1)}:{mm.group(2)}"
        return (repo, rel, int(mm.group(3)), int(mm.group(4) or mm.group(3))) if repo in self.roots else None

    def file(self, repo: str, rel: str):
        key = (repo, rel)
        if key not in self.files:
            try:
                self.files[key] = _File(key, (self.roots[repo] / rel).read_text(errors="replace")) if Path(rel).suffix in LANG else None
            except OSError:
                self.files[key] = None
        return self.files[key]

    def cite(self, f: _File, pos: int) -> str:
        return (f"{f.key[0]}:" if self.multi else "") + f"{f.key[1]}:{f.line(pos)}"

    # ---- one route
    def route(self, eid: str) -> dict[str, dict]:
        if eid in self.routes:
            return self.routes[eid]
        self.routes[eid] = out = {}
        self.found[eid] = False
        e = self.m.things.get(eid) or {}
        here = self.place(e.get("at") or (e.get("trigger") or {}).get("at") or "")
        f = self.file(here[0], here[1]) if here else None
        if not f or not f.lang:
            return out
        self.vals: dict[tuple, list] = defaultdict(list)        # file -> (first line, last line, value) of this route's values
        self.named: dict[str, list[str]] = defaultdict(list)
        own = {f.key: f}
        for tid in list(e.get("logic") or []) + sorted(self.units.get(eid) or ()):
            th = self.m.things.get(tid) or {}
            p = self.place(th.get("at") or "")
            g = self.file(p[0], p[1]) if p else None
            if g and g.lang:
                own[g.key] = g
                if th.get("type") == "value":
                    self.vals[g.key].append((p[2], p[3], tid))
                    self.named[th.get("name") or ""].append(tid)
        for sib in sorted((self.roots[here[0]] / here[1]).parent.glob("*.go")) if f.lang == "go" else ():       # a Go package is its folder
            g = self.file(here[0], str(Path(here[1]).parent / sib.name)) if not sib.name.endswith("_test.go") else None
            if g:
                own.setdefault(g.key, g)
        self.own = list(own.values())
        self.byname: dict[str, list[_Fn]] = defaultdict(list)
        for g in self.own:
            for fn in g.fns:
                self.byname[fn.name].append(fn)
        self.memo: dict = {}
        self.callers: dict[int, list] = defaultdict(list)       # function -> (file, function, bracket) of the calls of it that were followed
        self.types: dict[str, list] = defaultdict(list)         # type -> (file, start, end) of its declarations in the route's own files
        for g in self.own:
            for name, (x, y) in self.decls(g).items():
                self.types[name].append((g, x, y))
        self.kinds = set(self.types) | {fn.qual for fns in self.byname.values() for fn in fns if fn.qual}
        fn, types = self.handler(f, here[2])
        self.top = fn
        objs = self.returned(fn, self.depth) if fn else []
        for t in types:         # every literal of the declared response type, and what is handed to a variant of it
            site = re.compile(rf"(?<![\w$.])(?:{WORD}\s*::\s*)*{re.escape(t)}\b\s*(?:::<[^{{}}();]*>\s*)?(\{{|::\s*[A-Z]\w*\s*\(|\()")
            for g in self.own:
                for mm in site.finditer(g.t):
                    o, k = mm.end() - 1, mm.group(1)
                    if o in g.close and not NOT_SITE.search(g.t[max(0, mm.start() - 60):mm.start()]) and (k == "(") == (g.lang == "py"):
                        inner = g.fn_at(mm.start())
                        objs += [self.obj(g, o, t, inner)] if k in "{(" else self.objects(g, o + 1, g.close[o], inner, self.depth)
        fields: dict[str, list] = defaultdict(list)
        self.flatten(objs, "", 0, fields, set())
        self.found[eid] = bool(fields)
        for path, entries in fields.items():
            vals, sites, self.wrote = {}, [], []
            for name, g, a, b, gfn, typ in entries:
                for v, how in self.near(g, a, b, gfn, set(), sites).items():
                    vals.setdefault(v, how)
                for v in self.named.get(f"{typ}.{name}") or () if typ else ():
                    vals.setdefault(v, "named Type.field")
            far = self.upstream(sites)
            cols = {}           # `row.amount` read in those statements: of what `row` was made from, the values that are the column `amount`
            for g, gfn, a, b, rows in sites:
                for mm in READ.finditer(g.t, a, b) if rows else ():
                    for c in re.findall(WORD, mm.group(2)) if mm.group(1) not in KEYWORDS else ():
                        cols.setdefault(norm(c), mm.group(1))
            for v in far:
                col = norm(v.rsplit("#", 1)[-1].rsplit(".", 1)[-1]) if "." in v.rsplit("#", 1)[-1] else ""
                if col in cols:
                    vals.setdefault(v, f"the column `{col}` read off `{cols[col]}`")
            first = next((e for e in entries if not EMPTY.match(e[1].t, *self.strip(e[1], e[2], e[3]))), entries[0])       # where it is filled, not its placeholder
            out[path] = {"values": list(vals), "inputs": [v for v in far if v not in vals], "at": self.cite(first[1], first[2]),
                         "written": list(dict.fromkeys(self.wrote))[:self.fan],
                         "how": ", ".join(sorted(set(vals.values()))) or ("made from other values only" if far else "no value of the route on its lines or in what it calls")}
        for path in sorted(out, key=lambda k: -k.count(".")):       # an object with no value of its own: those of its fields
            kids = [out[k] for k in out if k.startswith(path + ".") and k.count(".") == path.count(".") + 1] if not out[path]["values"] else []
            vals = list(dict.fromkeys(v for x in kids for v in x["values"]))
            if vals:
                out[path].update(values=vals, inputs=[v for v in out[path]["inputs"] if v not in vals], how="in its fields",
                                 written=list(dict.fromkeys(w for x in [out[path]] + kids for w in x["written"]))[:self.fan])
        return out

    def handler(self, f: _File, line: int):
        """(the handler function, the response types it declares) from the route's line."""
        p, t = f.start(line), f.t
        end = t.find("\n", p)
        fn = max((g for g in f.fns if f.line(g.a) <= line <= f.line(g.body)), key=lambda g: g.a, default=None)
        last = t.rfind("(", p, end)
        if not fn and f.lang == "js" and "=>" in t[p:max(end, f.close.get(last, end))]:       # `.get(path, async (req, res) => {`
            got = _body(f, t.index("=>", p) - 1)
            fn = _Fn(f, "", "", p, got[0], got[1]) if got else None
        if not fn:      # a decorator or an attribute above the function; else a handler named on a registration line
            fn = min((g for g in f.fns if 0 < f.line(g.a) - line <= 6), key=lambda g: g.a, default=None)
        for n in reversed(re.findall(WORD, t[p:end])) if not fn else ():
            fn = fn or self.callee(f, None, "", n, True)
        if not fn:
            return None, []
        head = t[min(p, fn.a):fn.body]
        ret = re.search(r"->\s*([^{]+)", head) if fn.f.lang in ("rs", "py") else None
        names = re.findall(r"(?<![\w$])([A-Z]\w*)", (ret.group(1) if ret else "") + " " + " ".join(re.findall(r"response_model\s*=\s*([\w.\[\]]+)", head)))
        return fn, list(dict.fromkeys(n for n in names if n not in NOT_A_TYPE and not n.endswith("Error")))[:2]

    def flatten(self, objs: list, prefix: str, level: int, fields: dict, seen: set) -> None:
        for o in objs:
            if (o["f"].key, o["at"]) in seen:
                continue
            seen.add((o["f"].key, o["at"]))
            for key, entries in o["fields"].items():
                fields[prefix + key] += [e for e in entries if e not in fields[prefix + key]]
                for name, g, a, b, gfn, typ in entries if level < self.depth else ():
                    self.flatten(self.objects(g, a, b, gfn, self.depth), prefix + key + ".", level + 1, fields, seen)

    # ---- values
    def vals_in(self, f: _File, a: int, b: int) -> list[str]:
        la, lb = f.line(a), f.line(max(a, b - 1))
        return [v for x, y, v in self.vals.get(f.key) or () if x <= lb and y >= la]

    def inside(self, g: _Fn, hops: int) -> dict[str, str]:
        """The route's values inside a function; when it holds none, inside the functions it calls, `hops` deep."""
        key = ("in", id(g), hops)
        if key not in self.memo:
            self.memo[key] = out = dict.fromkeys(self.vals_in(g.f, g.a, g.b), f"in {g.name}()")
            for h in self.calls(g.f, g.body, g.b, g) if hops > 1 and not out else ():
                for v in self.inside(h, hops - 1):
                    out.setdefault(v, f"in {h.name}(), called by {g.name}()")
        return self.memo[key]

    def behind(self, f: _File, a: int, b: int, fn) -> dict[str, str]:
        """The values on the lines of a statement and inside what it calls."""
        key = ("behind", f.key, a, b)
        if key not in self.memo:
            self.memo[key] = out = dict.fromkeys(self.vals_in(f, a, b), "on its own lines")
            for g in self.calls(f, a, b, fn):
                for v, how in self.inside(g, self.depth).items():
                    out.setdefault(v, how)
        return self.memo[key]

    def near(self, f: _File, a: int, b: int, fn, seen: set, sites: list, rows: bool = True, deep: int = 0) -> dict[str, str]:
        """The values behind an expression of function `fn`: on its lines, in what it calls, when it is a local or a
        field of one, behind that, and behind what was put in the fields of an accumulator it reads. `sites`: the
        statements looked at, for `upstream`; `rows`: the expression still is the rows it was made from (`x`,
        `x.filter(..)`), not a count or a sum of them; `deep`: it was put in an accumulator, so what the function it
        calls returns is read a statement at a time, that many calls deep."""
        if (f.key, a, b) in seen or len(seen) > self.names:
            return {}
        seen.add((f.key, a, b))
        sites.append((f, fn, a, b, rows))
        out = dict(self.behind(f, a, b, fn))
        put = self.filled(f, fn, a, b) if fn else []
        if fn and deep > 0:
            self.onpath(fn)         # the route's calls are walked first, so `passed` sees every call of this function
        more = self.handed(f, a, b, fn, rows, deep) if fn and deep > 0 else []
        name, p, b = self.local(f, a, b)
        if not name or not fn or FOLDS.search(f.t, p, b):       # `rows.len()`, `rows.iter().sum()`: made from the rows, not the rows
            name = ""
        elif FIELD.match(f.t, p, b):        # a field of a local: the same field of the object the local holds
            more += [(g, x, y, gfn, rows, deep) for _, g, x, y, gfn, _t in self.member(f, fn, name, p, b, a)[0]]
        else:       # a local: the statements that declare or fill it; a parameter: what each followed call passed
            rows = rows and not self.steps(f, p, b)[0]
            more += [(f, ia, sb, fn, rows, deep) for sa, sb, ia in self.defs(fn, name, a)]
            more += [(f2, x, y, fn2, rows, deep) for f2, fn2, x, y in self.passed(fn, name, a)]
        for g, x, y, gfn, r, d in more:
            for v, how in self.near(g, x, y, gfn, seen, sites, r, d).items():
                out.setdefault(v, how)
        for g, x, y, gfn in put:        # what was put in a field it reads
            self.wrote.append(self.cite(g, x))
            for v, how in self.near(g, x, y, gfn, seen, sites, True, self.depth).items():
                out.setdefault(v, how if how.startswith("put in a field") else f"put in a field it reads: {how}")
        return out

    def upstream(self, sites: list) -> dict[str, str]:
        """What the statements were made from: the names they read, followed to the statements that declare or fill
        them (and the loops, arms and closures those sit in) and to what a caller passed, `names` names far."""
        out, seen, done, queue, left = {}, set(), set(), [], self.names

        def push(f, fn, a, b):
            for n in self.reads(f, fn, a, b):
                if (id(fn), n, a) not in seen:
                    seen.add((id(fn), n, a))
                    queue.append((f, fn, n, a))
            for g, x, y, gfn in self.filled(f, fn, a, b):       # what was put in a field of an accumulator it reads
                if (id(gfn), x, y) not in seen:
                    seen.add((id(gfn), x, y))
                    queue.append((g, gfn, "", (x, y)))
        for f, fn, a, b, _ in sites:
            if fn:
                push(f, fn, a, b)
        while queue and left > 0:
            f, fn, n, at = queue.pop(0)
            new = [(f, fn, sa, sb) for sa, sb, _ in self.defs(fn, n, at)] + self.passed(fn, n, at) if n else [(f, fn) + at]
            new = [(g, gfn, x, y) for g, gfn, x, y in new if (id(gfn), x) not in done]
            left -= bool(new)
            for g, gfn, x, y in new:
                done.add((id(gfn), x))
                for v in self.behind(g, x, y, gfn):
                    out.setdefault(v, n or "a field")
                push(g, gfn, x, y)
        return out

    def reads(self, f: _File, fn: _Fn, a: int, b: int) -> list[str]:
        """The names a statement reads, with those of the loop, arm or closure it sits in (not out of strings)."""
        key = ("reads", f.key, a, b)
        if key not in self.memo:
            texts, o = [f.t[a:b]], f.around(a)
            while o != -1 and o >= fn.body:
                if f.t[o] == "{":
                    ha = _stmt(f, o, fn.body, fn.b)[0]
                    if LOOP.search(f.t[ha:o]):
                        texts.append(f.t[ha:o])
                o = f.parent[o]
            quoted = r'"[^"\n]*"|`[^`]*`' + ("" if f.lang == "rs" else r"|'[^'\n]*'")
            self.memo[key] = list(dict.fromkeys(n for s in texts for n in NAME.findall(re.sub(quoted, " ", s)) if n not in KEYWORDS))
        return self.memo[key]

    # ---- names of a function
    def local(self, f: _File, a: int, b: int) -> tuple[str, int, int]:
        """(name, where it ends, where the expression ends) when an expression is a local or reads off one: `x`,
        `x.rows`, `x.filter(..)`, `x ?? []`. A comparison or arithmetic on it (`x.length > n`, `!!x[n]`) is not the local."""
        a, b = self.strip(f, a, b)
        mm = LOCAL.match(f.t, a, b)
        if not mm or mm.group(1) in KEYWORDS:
            return "", a, b
        j = self.steps(f, mm.end(), b)[1]
        return (mm.group(1), mm.end(), b) if re.match(r"\s*(?:$|\?\?|\|\|)", f.t[j:b]) else ("", a, b)

    def steps(self, f: _File, j: int, b: int) -> tuple[bool, int]:
        """A chain of `.field`, `.method(..)`, `[..]`, `?` from j: (does a call in it make something else of the rows, where it ends)."""
        t, other = f.t, False
        while j < b:
            step = STEP.match(t, j, b)
            k = step.end() if step else f.close.get(j, j - 1) + 1 if t[j] in "([" else j
            if k <= j:
                break
            other |= bool(step and step.group(1) and t[k:k + 1] == "(" and step.group(1) not in KEEPS)
            j = k
        return other, j

    def member(self, f: _File, fn: _Fn, name: str, p: int, b: int, at: int) -> tuple[list, int]:
        """(the entries a chain of fields off a local comes to, where the chain ends): `report.summary.period` is
        the `period` of the object `summary` holds in the object `report` holds. A field not found ends it there."""
        entries, objs = [], self.held(f, fn, name, at)
        while True:
            mm = FIELD.match(f.t, p, b)
            nxt = [e for o in objs for e in o["fields"].get(norm(mm.group(1))) or ()] if mm else []
            if not nxt:
                return entries, p
            entries, p = nxt, mm.end()
            objs = [o for _, g, x, y, gfn, _t in entries for o in self.objects(g, x, y, gfn, self.depth)]

    def defs(self, fn: _Fn, name: str, at: int) -> list[tuple[int, int, int]]:
        """(start, end, where its right side starts) of the statements of a function that declare or fill a name, as
        seen from position `at`: a declaration from its own block on, the parameter of a closure or an arm inside it,
        the item of a loop inside the loop; a statement that fills the name (`x.push(..)`, `x.total = ..`, `&mut x`)
        from anywhere."""
        key = ("defs", fn.f.key, fn.a, fn.b)
        if key not in self.kept:        # every name of the function with the statements that declare or fill it
            f, t = fn.f, fn.f.t
            self.kept[key] = found = defaultdict(list)
            roles: dict[tuple[int, int], tuple] = {}
            for mm in IDENT.finditer(t, fn.body, fn.b):
                n, pos = mm.group(0), mm.start()
                a, b = _stmt(f, pos, fn.body, fn.b)
                if (a, b) not in roles:
                    s = t[a:b]
                    bound = {x for g in CLOSURE.findall(s) for x in re.findall(WORD, " ".join(g))}
                    filled = set(MUT.findall(s)) | {x.group(1) for x in [FILLS.match(s)] if x}
                    lets = {x for pat in LETS.findall(s) for x in re.findall(LOW, pat)} if f.lang == "rs" and HEAD.match(s) else set()
                    roles[(a, b)] = (-1 if lets else _lhs(s, f.lang), bound, filled, s, set(), lets)
                k, bound, filled, s, had, lets = roles[(a, b)]
                if n in had:
                    continue
                lo, hi, ia = fn.body, fn.b, a
                if n in lets:       # a name bound by a condition: inside the block that follows
                    lo, hi = a, f.close.get(b, b) if t[b:b + 1] == "{" else b
                elif k >= 0 and pos - a < k:
                    o = f.around(pos)
                    if o >= a and t[o] == "[" and (t[o - 1].isalnum() or t[o - 1] in "_$)]"):
                        continue        # `by_day[row.day] = ..`: the key is read, not set
                    ia = a + k + 1 + (s[k + 1:k + 2] == ">")
                    if f.lang != "py" and (DECL.match(s) or s[k - 1:k] == ":" or s[k + 1:k + 2] == ">"):
                        o = f.around(a)         # a declaration: its block; a loop's item or an arm's name: what follows
                        lo, hi = a, f.close[b] if t[b:b + 1] == "{" and b in f.close else b if s[k + 1:k + 2] == ">" else f.close[o] if o >= fn.body else fn.b
                elif n in bound:
                    lo, hi = a, b       # a closure's parameter
                elif n not in filled:
                    continue
                had.add(n)
                found[n].append((a, b, ia, lo, hi))
        return [(a, b, ia) for a, b, ia, lo, hi in self.kept[key].get(name) or () if lo <= at <= hi]

    def params(self, fn: _Fn) -> dict[str, int]:
        """parameter name -> its place among the arguments of a call (the receiver `self` is not one)."""
        key = ("params", fn.f.key, fn.a, fn.b)
        if key not in self.kept:
            f, parts = fn.f, []
            o = f.t.find("(", fn.a, fn.body)
            for x, y in self.parts(f, o) if o in f.close and f.close[o] < fn.body else ():
                last = f.t[parts[-1][0]:parts[-1][1]] if parts else ""
                if last.count("<") > len(re.findall(r"(?<![-=])>", last)):
                    parts[-1] = (parts[-1][0], y)       # a comma inside `Map<K, V>`
                elif not SELF.match(f.t, x, y):
                    parts.append((x, y))
            self.kept[key] = out = {}
            self.kept[("said",) + key[1:]] = said = {}      # parameter -> its text, for the type written on it
            for k, (x, y) in enumerate(parts):
                head = re.split(r":(?!:)|=", f.t[x:y])[0]
                for n in re.findall(LOW, head)[:8 if head.lstrip()[:1] in "{[(" else 1]:        # `{ a, b }: Props` names several
                    if n not in KEYWORDS:
                        out.setdefault(n, k)
                        if head.lstrip()[:1] not in "{[(":
                            said.setdefault(n, f.t[x:y])
        return self.kept[key]

    def fn_at(self, f: _File, pos: int):
        """The function around a position: one of the file's, else the route's handler when it is a callback with no name."""
        top = self.top if self.top and not self.top.name and self.top.f is f and self.top.a <= pos < self.top.b else None
        return f.fn_at(pos) or top

    def onpath(self, fn: _Fn) -> bool:
        """Is a function the route's handler or one it reaches by the calls this reader follows? Walking them also
        lets `passed` see every call on the route's paths: what is put in an accumulator comes from all of them.
        (Past `names` functions it is not told: every function counts.)"""
        if "onpath" not in self.memo:
            self.memo["onpath"] = seen = {id(self.top)} if self.top else set()
            queue = [self.top] if self.top else []
            while queue and len(seen) <= self.names:
                g = queue.pop()
                for h in self.calls(g.f, g.body, g.b, g):
                    if id(h) not in seen:
                        seen.add(id(h))
                        queue.append(h)
        return len(self.memo["onpath"]) > self.names or id(fn) in self.memo["onpath"]

    def passed(self, fn: _Fn, name: str, at: int) -> list[tuple]:
        """(file, function, start, end) of the argument each followed call of `fn` passes for a parameter that the
        function does not declare again (a statement that only fills it, `x.push(..)`, `x.total += ..`, `&mut x`, does not)."""
        key = ("param", id(fn), name, at)
        if key not in self.memo:
            t = fn.f.t
            again = [sa for sa, sb, ia in self.defs(fn, name, at) if not (t.startswith(name, sa + 1 if t[sa] == "*" else sa) and (
                t[sa] == "*" or t[sa + len(name):sb].lstrip()[:1] in (".", "[", "?")) or (ia == sa and name in MUT.findall(t, sa, sb)))]
            self.memo[key] = self.params(fn).get(name, -1) if not again else -1
        k, out = self.memo[key], []
        for f2, fn2, o in self.callers.get(id(fn)) or () if k >= 0 else ():
            args = self.parts(f2, o)
            if k < len(args):
                out.append((f2, fn2, args[k][0], args[k][1]))
        return out

    def held(self, f: _File, fn: _Fn, name: str, at: int) -> list[dict]:
        """The objects a local holds, as seen from position `at`: those of its declarations, of what is pushed into
        it, and for a parameter of what each followed call passed."""
        out = []
        for sa, sb, ia in self.defs(fn, name, at):
            mm = PUSH.match(f.t, sa + len(name), sb) if f.t.startswith(name, sa) else None
            x, y = (mm.end(), f.close.get(mm.end() - 1, sb)) if mm else (ia, sb)
            if mm or ia > sa:
                out += [o for o in self.objects(f, x, y, fn, self.depth) if o not in out]
        for f2, fn2, x, y in self.passed(fn, name, at):
            out += [o for o in self.objects(f2, x, y, fn2, self.depth) if o not in out]
        return out

    # ---- accumulators: the type a name holds, what is put in a field of that type, where it is read
    def decls(self, f: _File) -> dict[str, tuple[int, int]]:
        """type -> (start, end) of the body of its declaration in a file (a struct, a class, an interface)."""
        key = ("decls", f.key)
        if key not in self.kept:
            self.kept[key] = out = {}
            for mm in re.finditer(r"(?m)^([ \t]*)class[ \t]+(\w+)[^\n]*", f.t) if f.lang == "py" else ():
                out[mm.group(2)] = (mm.end(), f.block_end(mm.end(), len(mm.group(1).expandtabs(4))))
            for mm in re.finditer(TYPE_DECL[f.lang], f.t) if f.lang in TYPE_DECL else ():
                if mm.end() - 1 in f.close:
                    out[mm.group(1) or mm.group(2)] = (mm.end(), f.close[mm.end() - 1])
        return self.kept[key]

    def known(self, text: str, fn=None) -> set[str]:
        """The types of the route's own files a piece of text names (`Self` is the type of the method it is in)."""
        return {fn.qual if w == "Self" and fn else w for w in re.findall(WORD, text)} & self.kinds

    def ftype(self, typ: str, field: str) -> set[str]:
        """The types a type's declaration names for a field: `by_day: BTreeMap<String, Totals>` and `this.byDay =
        new Totals()` give Totals. A container and what it holds are not told apart."""
        key = ("ftype", typ, field)
        if key not in self.memo:
            said, fld = [], re.escape(field)
            for g, x, y in self.types.get(typ) or ():
                if ("top", g.key, x) not in self.kept:      # the body without what is inside its brackets (methods, literals)
                    parts, j, k = [], x, bisect_left(g.opens, x)
                    while k < len(g.opens) and g.opens[k] < y:
                        parts.append(g.t[j:g.opens[k]])
                        j = g.close[g.opens[k]] + 1
                        k = bisect_left(g.opens, j)
                    self.kept[("top", g.key, x)] = " ".join(parts) + g.t[min(j, y):y]
                mods = r"(?m)^[ \t]*(?:(?:pub|private|public|protected|readonly|static|declare)\s+)*"
                said += re.findall(mods + (rf"{fld}[ \t]+([^\n]+)" if g.lang == "go" else rf"{fld}\s*[?!]?\s*:(?!:)([^\n=]+)"), self.kept[("top", g.key, x)])
                said += re.findall(rf"\b(?:self|this)\s*\.\s*{fld}\s*((?::[^=\n]+)?=\s*(?:new\s+)?[\w.:]+)\s*[({{]", g.t[x:y])      # set where it is constructed
            self.memo[key] = self.known(" ".join(said))
        return self.memo[key]

    def me(self, fn: _Fn) -> str:
        """What a method calls the object it is a method of."""
        mm = re.match(r"func\s*\(\s*(\w+)", fn.f.t[fn.a:fn.body]) if fn.f.lang == "go" else None
        return "" if not fn.qual else mm.group(1) if mm else "" if fn.f.lang == "go" else "this" if fn.f.lang == "js" else "self"

    def ret(self, g: _Fn):
        """The one type a function's head says it returns; "" when it names none or several; None when it says nothing."""
        t = g.f.t
        c = g.f.close.get(t.find("(", g.a, g.body), -1)
        text = t[c + 1:g.body] if -1 < c < g.body else ""
        out = self.known(text, g)
        return out.pop() if len(out) == 1 else "" if text.strip(" \t\n{:") else None

    def kind(self, f: _File, fn, name: str, at: int, hops: int = 3) -> str:
        """The type a name holds at a position, where the code says so (else ""): `self` / `this` / a Go receiver in a
        method; a declaration or a parameter with its type written; a name declared from a constructor or a literal
        of the type, from a call of a function whose head says what it returns, from another such name (`&mut acc`,
        either branch of an `if`, its place in a written-out list of tuples), from a field whose declaration names
        one type; an untyped parameter: what each followed call passed."""
        key = ("kind", id(fn), name, at)
        if not fn or hops < 0:
            return ""
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = ""         # a name declared from itself ends here
        t, out, declared = f.t, set(), False
        if name == self.me(fn):
            out, declared = {fn.qual}, True
        for sa, sb, ia in self.defs(fn, name, at) if not declared else ():
            loop = t[ia - 1:ia + 1] in ("in", "of")
            lhs = t[sa:ia - 1 if loop else ia]
            mm = next((x for x in NAME.finditer(lhs) if x.group(1) == name), None)
            if ia <= sa or not mm or re.match(r"\s*[.\[]", lhs[mm.end():]) or re.search(r"[-+*/%|&^<>?]\s*=\s*$", lhs):
                continue        # a statement that fills it, not one that declares it
            declared = True
            names = [n for n in NAME.findall(lhs) if n not in KEYWORDS]
            tuples = [x for x in ([re.sub(r"^&\s*(?:mut\s+)?", "", y.strip()) for y in part.split(",")] for part in re.findall(r"[(\[]([^()\[\]{}]*)[)\]]", t[ia:sb]))
                      if len(x) == len(names) > 1 and name in names]
            for items in tuples:        # `for (label, acc) in [("a", &mut x), ("b", &mut y)]`: its place in each tuple
                out |= {self.kind(f, fn, items[names.index(name)], sa, hops - 1)} if re.fullmatch(LOW, items[names.index(name)]) else set()
            if not tuples:      # else what is right of it (`for (key, row) in &self.rows`: which of the names is the row is not told apart)
                out |= (self.known(lhs[mm.end():], fn) if len(names) < 2 else set()) or self.kind_of(f, fn, ia + loop, sb, hops - 1)
        if not declared:
            mm = next((x for x in BARE.finditer(t, fn.body, at) if x.group(1) == name), None)      # `var acc Totals`
            self.params(fn)
            out = self.known(mm.group(2), fn) if mm else self.known(self.kept[("said", fn.f.key, fn.a, fn.b)].get(name, ""), fn) \
                or {k for f2, fn2, x, y in self.passed(fn, name, at) for k in self.kind_of(f2, fn2, x, y, hops - 1)}
        out.discard("")
        self.memo[key] = out.pop() if len(out) == 1 else ""
        return self.memo[key]

    def kind_of(self, f: _File, fn, a: int, b: int, hops: int) -> set[str]:
        """The types an expression holds, as `kind` reads them."""
        a, b = self.strip(f, a, b)
        t = f.t
        if a >= b or hops < 0:
            return set()
        mm = MADE.match(t, a, b)
        if mm and f.close.get(mm.end() - 1) == b - 1:       # `Totals::new(..)`, `Totals { .. }`, `new Totals(..)`, `make_totals(..)`
            path = [fn.qual if w == "Self" else w for w in re.findall(WORD, mm.group(1))]
            typ = next((w for w in reversed(path) if w in self.kinds), "")
            c = [g for g in self.byname.get(path[-1]) or () if g.qual == typ] if typ else []
            g = c[0] if len(c) == 1 else None if typ else self.callee(f, fn, mm.group(1)[:mm.group(1).rfind(path[-1])], path[-1], False)
            got = self.ret(g) if g else None
            return {got} if got else {typ} if typ and (path[-1] == typ or got is None and (not c or f.lang != "rs")) else set()
        name, p, e = self.local(f, a, b)
        if name and p == e:
            return {self.kind(f, fn, name, a, hops - 1)} - {""}
        mm = READ.match(t, a, b)
        if mm and self.steps(f, mm.end(), b)[1] >= b:       # off a field: `self.rows.entry(key).or_default()`
            out = {self.kind(f, fn, mm.group(1), a, hops - 1)}
            for field in re.findall(WORD, mm.group(2)):
                out = self.ftype(next(iter(out)), field) if len(out) == 1 else set()
            return set(out) - {""}
        return {self.kind(f, fn, n, a, hops - 1) for n in BORROWED.findall(t, a, b)} - {""} if re.match(r"(?:if|match)\b", t[a:b]) else set()

    def method(self, f: _File, fn, at: int, name: str):
        """The method a call names when the code says the type it is called on: `acc.add(..)` with `acc` a Totals,
        `self.totals.add(..)` and `self.by_day.entry(day).or_default().add(..)` with the field declared as one type
        that has such a method. `at`: where the name starts."""
        key = ("method", f.key, at)
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = None
        t, j = f.t, at
        while True:         # back over `recv.field.call(..)[..]?.` to where the chain starts
            k = j
            while k > 0 and t[k - 1].isspace():
                k -= 1
            if t[k - 1:k] != ".":
                break
            k -= 1
            while k > 0 and (t[k - 1].isspace() or t[k - 1] in "?)]"):
                k = f.open.get(k - 1, -1) if t[k - 1] in ")]" else k - 1
            w = k
            while w > 0 and (t[w - 1].isalnum() or t[w - 1] in "_$"):
                w -= 1
            if w == k:
                return None
            j = w
        root = re.match(LOW, t[j:at]) if j < at and t[max(0, j - 2):j] != "::" else None
        if not root or root.group(0) in KEYWORDS - {"self", "this"}:
            return None
        fields, p = [], j + root.end()
        while FIELD.match(t, p, at):
            fields.append(FIELD.match(t, p, at).group(1))
            p = FIELD.match(t, p, at).end()
        if not fields and t[p:at].strip(" \t\n?") != ".":        # `rows.iter().map(..)`: not called on the name itself
            return None
        out = {self.kind(f, fn, root.group(0), j)}
        for field in fields:
            out = self.ftype(next(iter(out)), field) if len(out) == 1 else set()
        c = [g for g in self.byname.get(name) or () if g.qual and g.qual in out]
        self.memo[key] = c[0] if len(c) == 1 else None
        return self.memo[key]

    def sets(self, f: _File, field: str) -> list[tuple]:
        """(function, name, where, start, end) of what a file puts in a field so named of a name: `x.f = e`,
        `x.f += e`, `x.f[k] = e`, `x.f.entry(k).or_default().n += e` (what is right of it); `x.f.push(e)`,
        `x.f.add(e)` as a statement of its own (the arguments); `&mut x.f` handed to a call (the statement); and the
        same on a name declared from it (`let slot = x.f.entry(k).or_default(); slot.n += e`, `if let Some(e) =
        x.f.get_mut(k) { e.add(v) }`). Whose field it is, `writes` says."""
        key = ("sets", f.key, field, self.top.a if self.top and not self.top.name and self.top.f is f else -1)
        if key in self.kept:
            return self.kept[key]
        self.kept[key] = out = []
        t = f.t

        def args(x: int, y: int):        # of the call a statement ends with
            while y > x and t[y - 1] in "? \t\n;":
                y -= 1
            o = f.open.get(y - 1, -1) if t[y - 1:y] == ")" else -1
            return (o + 1, y - 1) if o > x and t[o + 1:y - 1].strip() else None
        if ("dots", f.key) not in self.kept:       # every `name.field` of the file, once
            self.kept[("dots", f.key)] = dots = defaultdict(list)
            for mm in re.finditer(rf"(?<![\w$.])({LOW})\s*\??\.\s*({WORD})", t):
                dots[mm.group(2)].append(mm)
        for mm in self.kept[("dots", f.key)].get(field) or ():
            fn = self.fn_at(f, mm.start())
            if not fn or mm.start() < fn.body:
                continue
            sa, sb = _stmt(f, mm.start(), fn.body, fn.b)
            lead, j = t[sa:mm.start()], self.steps(f, mm.end(), sb)[1]
            o = f.around(mm.start())
            end = f.close[o] if o >= sa and t[o] in "([" else sb         # inside the brackets of a call: `rows.forEach(r => acc.total += r.cost)`
            put = ASSIGN.match(t, j, end)
            if re.search(r"(?:^|=>)\s*\*?\s*$", lead):
                span = (put.end(), end) if put else args(mm.end(), j) if not t[j:end].strip(" \t\n;") else None
                out += [(fn, mm.group(1), mm.start()) + span] if span else []
            elif re.search(r"&\s*mut\s+$", lead):
                out.append((fn, mm.group(1), mm.start(), sa, sb))
            else:       # a name declared from it, then written through
                k = _lhs(t[sa:sb], f.lang)
                if k < 0 or sa + k >= mm.start() or re.sub(r"^(?:=>?|in\b|of\b|n\b|f\b)|[\s&*]|\bmut\b", "", t[sa + k:mm.start()]):
                    continue
                o = f.around(sa)
                hi = f.close[sb] if t[sb:sb + 1] == "{" and sb in f.close else f.close[o] if o >= fn.body else fn.b
                for n in [n for n in NAME.findall(t[sa:sa + k]) if n not in KEYWORDS]:
                    for a2, b2, ia2 in self.defs(fn, n, sb):
                        own = re.match(rf"(\*\s*)?{re.escape(n)}(?![\w$])\s*([.\[])?", t[a2:b2]) if sb <= a2 < hi else None
                        span = None if not own else (ia2, b2) if ia2 > a2 and (own.group(1) or own.group(2)) else args(a2, b2) if ia2 == a2 and own.group(2) else None
                        out += [(fn, mm.group(1), mm.start()) + span] if span else []
        return out

    def writes(self, typ: str, field: str) -> list[tuple]:
        """(file, start, end, function) of what the route's own files put in a field of a type, `fan` of them at most."""
        key = ("writes", typ, field)
        if key not in self.memo:
            self.memo[key] = out = []
            for g in self.own:
                for gfn, name, at, x, y in self.sets(g, field):         # in a method of the type, or in a function on the route's paths
                    if len(out) < self.fan and self.kind(g, gfn, name, at) == typ and (name == self.me(gfn) or self.onpath(gfn)) and (g, x, y, gfn) not in out:
                        out.append((g, x, y, gfn))
        return self.memo[key]

    def filled(self, f: _File, fn: _Fn, a: int, b: int) -> list[tuple]:
        """What was put in the fields a piece of code reads off a name of a known type (`acc.totals`, `self.rows`,
        `acc.stats.total`), and in the fields of itself that a method called on such a name reads (`acc.finish()`)."""
        key = ("filled", f.key, a, b)
        if key not in self.memo:
            self.memo[key] = out = []
            t, fields = f.t, []
            for mm in READ.finditer(t, a, b):
                typ, last = {self.kind(f, fn, mm.group(1), mm.start())} if not COUNTS.match(t, mm.end()) else set(), None
                for field in re.findall(WORD, mm.group(2)):         # `acc.stats.total`: the last field of the chain that something is put in
                    if len(typ) != 1 or "" in typ:
                        break
                    last = (next(iter(typ)), field) if self.writes(next(iter(typ)), field) else last
                    typ = self.ftype(next(iter(typ)), field)
                fields += [last] if last else []
            for mm in CALL.finditer(t, a, b):
                g = self.method(f, fn, mm.start(2), mm.group(2)) if mm.group(2) not in KEYWORDS else None
                if g and ("reads", id(g)) not in self.memo:
                    me = self.me(g)
                    self.memo[("reads", id(g))] = [(g.qual, re.match(WORD, rd.group(2).lstrip(" \t\n?.")).group(0))
                                                   for rd in READ.finditer(g.f.t, g.body, g.b) if rd.group(1) == me]
                fields += self.memo[("reads", id(g))] if g else []
            for typ, field in dict.fromkeys(fields):
                out += [w for w in self.writes(typ, field) if w not in out]
        return self.memo[key]

    def handed(self, f: _File, a: int, b: int, fn: _Fn, rows: bool, deep: int) -> list[tuple]:
        """What an expression that was put in an accumulator hands on: what the one function it calls returns, a
        statement at a time (`Item::from_row(row)`: the fields it sets from the row), else the parts of a wrapper."""
        x, y = self.strip(f, a, b)
        t = f.t
        o = f.open.get(y - 1, -1) if y > x and t[y - 1] == ")" else -1
        mm = CALL_END.search(t, x, o) if o > x else None
        g = self.callee(f, fn, mm.group(1), mm.group(2), t[x:mm.start()].rstrip()[-1:] == ".", o) if mm and mm.group(2) not in KEYWORDS else None
        if g:
            return [(g.f, ra, rb, g, rows, deep - 1) for ra, rb in self.returns(g.f, g.body, g.b, g)]
        wrap = WRAP.match(t, x, y) if mm else None
        return [(f, px, py, fn, rows, deep) for px, py in self.parts(f, o)] if wrap and wrap.end() - 1 == o else []

    # ---- calls
    def calls(self, f: _File, a: int, b: int, fn) -> list[_Fn]:
        """The functions a piece of code calls, where the call names one function of the route's own files."""
        key = ("calls", f.key, a, b)
        if key not in self.memo:
            self.memo[key] = out = []
            for mm in CALL.finditer(f.t, a, b):
                g = self.callee(f, fn, mm.group(1), mm.group(2), f.t[max(a, mm.start() - 40):mm.start()].rstrip()[-1:] == ".", mm.end() - 1) \
                    if mm.group(2) not in KEYWORDS else None
                if g and g not in out and g is not fn:
                    out.append(g)
        return self.memo[key]

    def callee(self, f: _File, fn, quals: str, name: str, method: bool, bracket: int = -1):
        """The one function a call names, or None. `bracket`: where its arguments open, kept for the parameters."""
        c = self.byname.get(name) or []
        qs = [q.strip() for q in re.split(r"::|\?\.|\.", quals) if q.strip()]
        at = f.t.rfind(name, max(0, bracket - 240), bracket) if c and fn and bracket >= 0 and (method or (qs and not qs[0][:1].isupper())) else -1
        g = self.method(f, fn, at, name) if at >= 0 else None
        if g:       # a method called on a name whose type the code says
            c = [g]
        elif qs and all(q in ("self", "Self", "this") for q in qs):
            c = [g for g in c if g.f is f and (not fn or not fn.qual or not g.qual or g.qual == fn.qual)]
        elif qs and qs[-1] not in ("super", "crate"):
            q = qs[-1]
            by = [g for g in c if g.qual == q] if q[:1].isupper() else [g for g in c if q in (g.f.stem, g.f.dir)]
            c = by if by or q[:1].isupper() or "::" in quals else [g for g in c if name not in COMMON]       # else a method of a value
        elif method:
            c = [g for g in c if name not in COMMON]
        else:
            c = [g for g in c if g.f is f] or [g for g in c if f.imports.get(name) in (g.f.stem, g.f.dir)] or [g for g in c if not g.qual] or c
        if len(c) > 1:      # several so named: the one whose type the caller's file names, when it names one only
            c = [g for g in c if g.qual and g.qual in f.types]
        g = c[0] if len(c) == 1 else None
        if g and fn and bracket >= 0 and (f, fn, bracket) not in self.callers[id(g)]:
            self.callers[id(g)].append((f, fn, bracket))
        return g

    # ---- objects
    def strip(self, f: _File, a: int, b: int) -> tuple[int, int]:
        """An expression without what is around it: `return`, `await`, `&`, brackets, `?`, `.await`, `.clone()`, `as T`."""
        t = f.t
        while a < b:
            mm, tail = LEAD.match(t, a, b), TAIL.search(t[a:b])
            if mm:
                a = mm.end()
            elif t[a].isspace():
                a += 1
            elif tail and (tail.start() > 0 or not t[a:b].strip("?;, \n\t")):
                b = a + tail.start()
            elif t[a] == "(" and f.close.get(a) == b - 1 and len(self.parts(f, a)) == 1:
                a, b = a + 1, b - 1
            else:
                break
        return a, b

    def parts(self, f: _File, o: int) -> list[tuple[int, int]]:
        """The comma-separated parts inside the bracket at o."""
        if ("parts", f.key, o) in self.kept:
            return self.kept[("parts", f.key, o)]
        t, out, a, j, c = f.t, [], o + 1, o + 1, f.close[o]
        self.kept[("parts", f.key, o)] = out
        while j <= c:
            if j == c or t[j] == ",":
                if t[a:j].strip():
                    out.append((a + len(t[a:j]) - len(t[a:j].lstrip()), a + len(t[a:j].rstrip())))
                a = j + 1
            j = f.close.get(j, j) + 1 if t[j] in "([{" and j != c else j + 1
        return out

    def obj(self, f: _File, o: int, typ: str, fn) -> dict:
        """The object literal that opens at o: field -> [(name, file, start, end, function, type)], with the fields
        set or added to on its name after it and those of the objects it spreads."""
        fields = defaultdict(list)
        out = {"f": f, "at": o, "type": typ, "fields": fields}
        spreads = []
        for a, b in self.parts(f, o):
            mm = ENTRY.match(f.t, a, b)
            if not mm or (mm.group(3) and (f.lang in ("py", "go") or mm.group(3) in KEYWORDS)):
                continue
            if mm.group(1):
                spreads.append((mm.end(), b))
            else:
                name = mm.group(2) or mm.group(3)
                fields[norm(name)].append((name, f, a if mm.group(3) else mm.end(), b, fn, typ))
        decl = DECLARED.match(f.t[_stmt(f, o, fn.body, fn.b)[0]:o]) if fn else None
        own = decl.group(1) if decl else ""
        p = f.parent.get(o, -1) if fn and not decl else -1
        if p >= 0 and f.t[p] == "(" and REDUCER.search(f.t, max(0, p - 40), p):        # what a reducer starts from: the closure's first name is it
            mm = next((mm for x, y in self.parts(f, p) if not x <= o < y for mm in [CLOSURE.search(f.t, x, y)] if mm), None)
            own = next((n for n in re.findall(WORD, " ".join(g for g in mm.groups() if g)) if n not in KEYWORDS), "") if mm else ""
        for a, b, ia in self.defs(fn, own, f.close[o]) if own else ():      # `let mut out = Type { .. }; out.field = expr;`
            mine = f.t.startswith(own, a)
            mm = SET.match(f.t[a:ia - 1], len(own)) if ia > a and mine else None
            add = ADDS.match(f.t, a + len(own), b) if mine and not mm else None        # `out.rows.push(row)`: what is pushed
            if mm:
                fields[norm(mm.group(1) or mm.group(2))].append((mm.group(1) or mm.group(2), f, ia, b, fn, typ))
            elif add:
                fields[norm(add.group(1))].append((add.group(1), f, add.end(), f.close.get(add.end() - 1, b), fn, typ))
        for a, b in spreads:
            for o2 in self.objects(f, a, b, fn, self.depth - 1):
                for k, v in o2["fields"].items():
                    fields.setdefault(k, v)
        return out

    def literal(self, f: _File, a: int, b: int):
        """(the bracket that opens it, its type) when an object literal starts at a."""
        t = f.t
        if t[a] == "{" and (f.lang in ("js", "py") or re.search(r"json!\s*\(\s*$", t[max(0, a - 16):a])):       # in Rust only inside `json!(..)`
            return a, ""
        mm = (RS_LIT if f.lang == "rs" else GO_LIT if f.lang == "go" else PY_LIT if f.lang == "py" else None)
        mm = mm.match(t, a, b) if mm else None
        if not mm or mm.end() - 1 not in f.close or (mm.group(1) or "") in KEYWORDS:
            return None
        if f.lang == "py" and (not re.search(r"(?:^|,)\s*\w+\s*=(?!=)", t[mm.end():f.close[mm.end() - 1]]) or self.byname.get(mm.group(1).split(".")[-1])):
            return None     # a call, not a model made from keyword arguments
        return mm.end() - 1, (mm.group(1) or "").split(".")[-1]

    def objects(self, f: _File, a: int, b: int, fn, hops: int) -> list[dict]:
        """The objects an expression is: a literal, the parts of a wrapper or a tuple, a closure's result, what a
        local or a field of one holds, the branches of a condition, else what the function it calls returns."""
        key = ("obj", f.key, a, b, hops)
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = out = []
        a, b = self.strip(f, a, b)
        t = f.t
        if a >= b or hops < 0:
            return out
        wrap = WRAP.match(t, a, b)
        o = wrap.end() - 1 if wrap else a if t[a] in "([" else -1
        if o >= 0 and f.close.get(o) == b - 1:
            for x, y in self.parts(f, o):
                cut = re.search(r"\s(?:async\s+)?for\s", t[x:y]) if f.lang == "py" else None        # a comprehension: its element
                out += self.objects(f, x, x + cut.start() if cut else y, fn, hops)
            return out
        lit = self.literal(f, a, b)
        if lit:
            out.append(self.obj(f, lit[0], lit[1], fn))
            return out
        for mm in RESULT.finditer(t, a, b):         # a closure's result: `rows.map(r => ({..}))`, `cache.get(key, || async { load().await })`
            x = mm.end()
            if t[x:x + 1] == "{" and x in f.close and not (f.lang == "js" and t[mm.start()] == "|"):
                for ra, rb in self.returns(f, x + 1, f.close[x], fn):
                    out += self.objects(f, ra, rb, fn, hops)
            elif t[x:x + 1] != "{":
                out += self.objects(f, x, _stmt(f, x, x, b)[1], fn, hops)
            if out:
                return out
        name, p, e = self.local(f, a, b)
        if name and fn:         # what a local holds, or a field of it, when nothing after makes something else of it
            entries, j = self.member(f, fn, name, p, e, a) if FIELD.match(t, p, e) else ([], p)
            if not self.steps(f, j, e)[0] and not FIELD.match(t, j, e) and not FOLDS.search(t[j:e]):
                for _, g, x, y, gfn, _t in entries:
                    out += self.objects(g, x, y, gfn, hops)
                out += self.held(f, fn, name, a) if j == p else []
            if out:
                return out
        if f.lang == "rs" and re.match(r"(?:if|match)\b", t[a:b]):       # each branch of an `if` or a `match`
            j = a
            while j < b:
                if t[j] == "{" and j in f.close:
                    arms = [(x + t[x:y].index("=>") + 2, y) for x, y in self.parts(f, j) if "=>" in t[x:y]] if t.startswith("match", a) else None
                    for x, y in arms if arms is not None else self.returns(f, j + 1, f.close[j], fn):
                        out += self.objects(f, x, y, fn, hops)
                j = f.close.get(j, j) + 1 if t[j] in "([{" else j + 1
            return out
        tern = re.match(r"[^?:]*\?(?![?.])", t[a:b]) if f.lang == "js" else None
        if tern and "(" not in tern.group(0):       # `cond ? a : b`
            j, depth = a + tern.end(), 0
            for k in range(j, b):
                depth += (t[k] in "([{") - (t[k] in ")]}")
                if t[k] == ":" and depth == 0:
                    return self.objects(f, j, k, fn, hops) + self.objects(f, k + 1, b, fn, hops)
        o = f.open.get(b - 1, -1) if t[b - 1] == ")" else -1
        mm = CALL_END.search(t, a, o) if o > a else None
        if mm:      # a call: the function it names; a call of none of the route's functions (a timer, a cache) hands its arguments on
            g = self.callee(f, fn, mm.group(1), mm.group(2), t[a:mm.start()].rstrip()[-1:] == ".", o)
            out += self.returned(g, hops - 1) if g else []
            for x, y in self.parts(f, o) if not out else ():
                if t[self.strip(f, x, y)[1] - 1] in ")}":
                    out += self.objects(f, x, y, fn, hops)
        return out

    def returns(self, f: _File, lo: int, hi: int, fn) -> list[tuple[int, int]]:
        """The expressions a body (lo..hi) returns: its `return`s outside any closure, its last expression, what it
        hands to a responder (`res.json(..)`)."""
        t, out = f.t, []
        for mm in re.finditer(r"(?<![\w$.])return\b", t[lo:hi]):
            p, o = lo + mm.start(), f.around(lo + mm.start())
            while o >= lo and not (t[o] == "{" and CLOSURE_OPEN.search(t[max(lo, o - 200):o])):
                o = f.parent[o]
            if o < lo and not any(g.a > lo and g.a <= p < g.b for g in f.fns):
                out.append((p + 6, _stmt(f, p, lo, hi)[1]))
        last = len(t[lo:hi].rstrip()) + lo - 1
        if f.lang == "rs" and last > lo and t[last] != ";":         # the last expression of a block is what it returns
            out.append((_stmt(f, last + 1, lo, hi)[0], last + 1))
        elif f.lang == "js" and fn and lo == fn.body and t[lo - 1:lo] != "{":
            out.append((lo, hi))        # an arrow with an expression body
        for mm in RESPOND.finditer(t, lo, hi):
            if mm.end() - 1 in f.close:
                out += self.parts(f, mm.end() - 1)
        return out

    def returned(self, g: _Fn, hops: int) -> list[dict]:
        """The objects a function returns."""
        key = ("ret", id(g), hops)
        if key not in self.memo:
            self.memo[key] = out = []
            for a, b in self.returns(g.f, g.body, g.b, g) if hops >= 0 else ():
                out += [o for o in self.objects(g.f, a, b, g, hops) if o not in out]
        return self.memo[key]


def fields_of(m, roots: dict[str, Path], route_id: str, depth: int = 3, names: int = 600, reader: _Reader | None = None, fan: int = 40) -> dict[str, dict]:
    """field of a route's response (compared form; a nested one as `parent.child`) -> {"values": [value ids on its own
    lines, in what it calls, its columns, or put in the accumulator it reads], "inputs": [value ids it was made from,
    nearest first], "at": "file:line", "written": ["file:line" of what filled the accumulator fields it reads],
    "how": "..."}. Show `values` and `inputs` together. `reader`: one `_Reader` kept over several routes."""
    return (reader or _Reader(m, roots, depth, names, fan)).route(route_id)


def lookup(fields: dict[str, dict], field: str) -> dict | None:
    """A block's field (`totals`, `data.totals`, `summary.expenseCount`) in a route's fields: the nested one it names,
    else the response's own, else the one nested field so named (several that differ: unknown)."""
    parts = [norm(x) for x in field.split(".") if norm(x)]
    if not parts:
        return None
    for key in ([".".join(parts[-2:])] if len(parts) > 1 else []) + [parts[-1]]:
        if key in fields:
            return fields[key]
    same = [v for k, v in fields.items() if k.endswith("." + ".".join(parts[-2:]))] or [v for k, v in fields.items() if k.endswith("." + parts[-1])]
    return same[0] if same and all(v["values"] == same[0]["values"] and v["inputs"] == same[0]["inputs"] for v in same) else None


def apply(m, roots: dict[str, Path], depth: int = 3, only: str = "", names: int = 600, fan: int = 40) -> dict:
    """Sets on every block that has routes and fields: b["values"] = {route id: [value ids]} for the fields it reads
    (only fields resolved to at least one value), b["inputs"] = the same for what those fields were made from (to be
    shown with the values, after them), b["field_at"] = {field: "file:line"}, b["written_at"] = {field: ["file:line"
    of what filled the accumulator fields it reads]}. `only`: a pattern on the page. Returns stats: (block, field) `pairs` looked
    at, resolved to exactly one value (`unique`), to more (`several`), to none (`none`; of them `made_from`: inputs
    only, `no_field`: the response object has no such field, `ambiguous`: several different nested fields are named
    so), `routes` whose response object was found, `routes_missing`, and `failed`: routes whose source this reader
    could not get through (counted as missing)."""
    rd = _Reader(m, roots, depth, names, fan)
    stats = dict.fromkeys(("pairs", "unique", "several", "none", "made_from", "no_field", "ambiguous", "routes", "routes_missing", "failed"), 0)

    def fields(r: str) -> dict:
        try:
            return rd.route(r)
        except (RecursionError, LookupError, ValueError, TypeError, AttributeError):      # odd source: said, not fatal to a build
            stats["failed"] += 1
            rd.routes[r], rd.found[r] = {}, False
            return {}
    for p in (m.product.get("components") or {}).get("pages") or []:
        if only and not re.search(only, p.get("page") or ""):
            continue
        for b in p.get("blocks") or []:
            for k in ("values", "inputs", "field_at", "written_at"):
                b.pop(k, None)
            routes = [r for r in b.get("routes") or [] if r in m.things]
            if not routes or not b.get("fields"):
                continue
            values, inputs, at, wrote = defaultdict(list), defaultdict(list), {}, {}
            for field in b["fields"]:
                hit = [(r, x) for r, x in ((r, lookup(fields(r), field)) for r in routes) if x]
                near = {v for _, x in hit for v in x["values"]}
                stats["pairs"] += 1
                stats["unique" if len(near) == 1 else "several" if near else "none"] += 1
                stats["made_from"] += bool(not near and any(x["inputs"] for _, x in hit))
                last = norm(field.split(".")[-1])
                stats["no_field" if not any(k.rsplit(".", 1)[-1] == last for r in routes for k in fields(r)) else "ambiguous"] += not hit
                for r, x in hit:
                    at.setdefault(field, x["at"])
                    if x["written"]:
                        wrote.setdefault(field, x["written"])
                    values[r] += [v for v in x["values"] if v not in values[r]]
                    inputs[r] += [v for v in x["inputs"] if v not in inputs[r]]
            if at:
                b["field_at"] = at
            if wrote:
                b["written_at"] = wrote
            if any(values.values()):
                b["values"] = {r: v for r, v in values.items() if v}
            if any(inputs.values()):
                b["inputs"] = {r: [v for v in vs if v not in values[r]] for r, vs in inputs.items() if vs}
    stats["routes"] = sum(1 for ok in rd.found.values() if ok)
    stats["routes_missing"] = len(rd.found) - stats["routes"]
    return stats
