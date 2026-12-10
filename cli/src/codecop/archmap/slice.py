"""In-code values split into steps, by parsing (no model): inputs -> steps -> output.

A value is what a function returns (one per key of a returned object or dict, one per name of a returned tuple). Its
steps are found by walking back from the output through the statements that assign or change the names it depends on;
every other statement is dropped. A step is one kept statement, or the header of a loop or branch whose body holds kept
statements (`for (const e of rows)`, `if (e.refund) continue`), with its parsed `in`, `out`, line range and code hash.
A call to a function of the repository is a helper (its own value, referenced by name); a helper that holds a parsed
statement is replaced by that statement's clauses (reduce.py). Python, TypeScript / JavaScript, Java and Go, with
tree-sitter: the node kinds that differ between the grammars are read through the small accessors below.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import tomllib
from dataclasses import dataclass, field
from importlib import resources

from tree_sitter import Language, Parser

LANG_OF = {".py": "python", ".ts": "ts", ".mts": "ts", ".cts": "ts", ".tsx": "tsx", ".js": "tsx", ".jsx": "tsx", ".mjs": "tsx",
           ".java": "java", ".go": "go", ".rs": "rust"}
_PARSERS: dict[str, Parser] = {}


def family(lang: str) -> str:
    """Languages whose functions can call each other: python, java, go; TypeScript and JavaScript are one."""
    return "ts" if lang in ("ts", "tsx") else lang


def parser(lang: str) -> Parser:
    if lang not in _PARSERS:
        if lang == "python":
            import tree_sitter_python as tsp
            _PARSERS[lang] = Parser(Language(tsp.language()))
        elif lang == "java":
            import tree_sitter_java as tsj
            _PARSERS[lang] = Parser(Language(tsj.language()))
        elif lang == "go":
            import tree_sitter_go as tsg
            _PARSERS[lang] = Parser(Language(tsg.language()))
        elif lang == "rust":
            import tree_sitter_rust as tsr
            _PARSERS[lang] = Parser(Language(tsr.language()))
        else:
            import tree_sitter_typescript as tst
            _PARSERS[lang] = Parser(Language(tst.language_typescript() if lang == "ts" else tst.language_tsx()))
    return _PARSERS[lang]


@functools.lru_cache(maxsize=1)
def rules() -> dict:
    return tomllib.loads(resources.files("codecop.rules").joinpath("arch_clauses.toml").read_text())


JSX_TYPES = {"jsx_element", "jsx_self_closing_element", "jsx_fragment"}


FUNC_TYPES = {"function_declaration", "generator_function_declaration", "method_definition", "function_definition",
              "method_declaration", "constructor_declaration", "function_item"}
ARROW_TYPES = {"arrow_function", "function_expression", "function", "lambda_expression", "func_literal", "closure_expression"}
LOOP_TYPES = {"for_in_statement", "for_statement", "while_statement", "do_statement", "enhanced_for_statement",
              "for_expression", "while_expression", "loop_expression"}
BRANCH_TYPES = {"if_statement", "switch_statement", "try_statement", "with_statement", "match_statement",
                "switch_expression", "expression_switch_statement", "type_switch_statement", "select_statement",
                "if_expression", "match_expression"}
IF_TYPES = {"if_statement", "if_expression"}
RET_TYPES = {"return_statement", "return_expression"}
BLOCK_TYPES = {"statement_block", "block", "statement_list"}
JUMP_TYPES = {"continue_statement", "break_statement", "return_statement", "throw_statement", "raise_statement",
              "return_expression", "continue_expression", "break_expression"}
ASSIGN_TYPES = {"assignment_expression", "augmented_assignment_expression", "assignment", "augmented_assignment",
                "assignment_statement", "short_var_declaration", "compound_assignment_expr"}
IDENT_TYPES = {"identifier", "shorthand_property_identifier"}
MEMBER_TYPES = {"member_expression", "attribute", "field_access", "selector_expression", "field_expression"}
INDEX_TYPES = {"subscript_expression", "subscript", "index_expression", "array_access"}
CALL_TYPES = {"call_expression", "call", "method_invocation"}
COMPUTE_TYPES = CALL_TYPES | {"binary_operator", "binary_expression"}
CLASS_TYPES = {"class_definition", "class_declaration", "class", "enum_declaration", "interface_declaration", "record_declaration",
                "impl_item"}
MUTATORS = {"push", "set", "add", "unshift", "splice", "append", "extend", "update", "setdefault", "insert", "sort",
            "reverse", "delete", "clear", "pop", "shift", "remove", "discard", "fill", "put", "putAll", "merge",
            "compute", "computeIfAbsent", "addAll", "removeIf"}
COMMON_METHODS = MUTATORS | {"map", "filter", "reduce", "get", "all", "first", "one", "query", "join", "keys", "values",
                             "items", "forEach", "find", "some", "every", "slice", "split", "toString", "then", "catch",
                             "includes", "count", "scalar", "order_by", "group_by", "options", "select", "where", "format",
                             "strip", "lower", "upper", "replace", "startswith", "endswith", "toFixed", "toISOString",
                             "getTime", "padStart", "trim", "flatMap", "entries", "has", "concat", "indexOf", "exec", "test",
                             # Java collections and streams
                             "stream", "mapToDouble", "mapToInt", "mapToLong", "sum", "collect", "size", "isEmpty",
                             "equals", "getOrDefault", "contains", "containsKey", "orElse", "orElseThrow", "of", "asList",
                             "valueOf", "getContent", "average", "getAsDouble", "max", "min", "length"}
KEYWORDS = {"self", "this", "true", "false", "null", "undefined", "None", "True", "False", "Math", "Number", "String",
            "Object", "Array", "Map", "Set", "Date", "JSON", "console", "await", "len", "sum", "min", "max", "round",
            "abs", "float", "int", "str", "list", "dict", "set", "tuple", "sorted", "range", "enumerate", "zip",
            "isinstance", "print", "any", "all", "map", "filter", "defaultdict", "Counter", "Boolean", "Promise",
            "nil", "append", "make", "float64", "float32", "int64", "int32", "Collectors"}


RUST_PATHS = {"scoped_identifier", "scoped_type_identifier", "lifetime", "type_arguments", "generic_type", "macro_invocation",
              "struct_pattern"}


def text(node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


# --- what differs between the grammars --------------------------------------------------------------------------------

def obj_of(node):
    """The object of a member or index expression (`o` of `o.x`, `m` of `m[k]`)."""
    for f in ("object", "value", "operand", "array"):
        c = node.child_by_field_name(f)
        if c is not None:
            return c
    return None


def prop_of(node):
    """The member name of `o.x` (property, attribute or field)."""
    return node.child_by_field_name("property") or node.child_by_field_name("attribute") or node.child_by_field_name("field")


def index_of(node):
    return node.child_by_field_name("index") or node.child_by_field_name("subscript")


def call_parts(n) -> tuple:
    """A call: (the node naming what is called, the object it is called on or None). `f(x)` -> (f, None);
    `o.f(x)` -> (f, o); Java `o.f(x)` and `f(x)` (method_invocation) alike."""
    if n.type == "method_invocation":
        return n.child_by_field_name("name"), n.child_by_field_name("object")
    fn = n.child_by_field_name("function")
    if fn is not None and fn.type == "generic_function":         # Rust `f::<T>(x)`
        fn = fn.child_by_field_name("function")
    if fn is None:
        return None, None
    if fn.type == "scoped_identifier":                            # Rust `Type::f(x)`, `module::f(x)`
        return fn.child_by_field_name("name"), None
    if fn.type in MEMBER_TYPES:
        return prop_of(fn), obj_of(fn)
    return (fn if fn.type == "identifier" else None), None


def is_callee(n) -> bool:
    """`n` is what a call calls (`o.f` of `o.f(x)`, `f` of Java `o.f(x)`)."""
    p = n.parent
    if p is None:
        return False
    if p.type == "method_invocation":
        nm = p.child_by_field_name("name")
        return nm is not None and nm.id == n.id
    fn = p.child_by_field_name("function") if p.type in CALL_TYPES else None
    return fn is not None and fn.id == n.id


def targets(left) -> list:
    """The assigned targets of a left-hand side (Go writes them as an expression list)."""
    if left is not None and left.type == "expression_list":
        return list(left.named_children)
    return [left] if left is not None else []


def one(node):
    """A Go expression list of one expression: that expression."""
    if node is not None and node.type == "expression_list" and len(node.named_children) == 1:
        return node.named_children[0]
    return node


def kids(block) -> list:
    """The statements of a block (Go keeps them in a statement list inside it), comments left out."""
    out = []
    for c in (block.named_children if block.type in BLOCK_TYPES else [block]):
        if c.type == "statement_list":
            out.extend(kids(c))
        elif c.type != "comment":
            out.append(c)
    return out


def loop_vars(n, src: bytes) -> list[str]:
    """Names a loop header binds: `for x of xs`, `for x in xs`, Java `for (T x : xs)`, Go `for _, x := range xs`."""
    left = n.child_by_field_name("left") or (n.child_by_field_name("pattern") if n.type == "for_expression" else None)
    if n.type == "enhanced_for_statement":
        left = n.child_by_field_name("name")
    if left is None and n.type == "for_statement":
        rc = next((c for c in n.named_children if c.type == "range_clause"), None)
        left = rc.child_by_field_name("left") if rc is not None else None
    if left is None:
        return []
    return [text(i, src) for i in _walk(left) if i.type == "identifier" and text(i, src) != "_"]


def header_cond(n):
    """What a loop or branch header reads: the condition, what is looped over."""
    c = n.child_by_field_name("condition") or n.child_by_field_name("right") or n.child_by_field_name("value")
    if c is None and n.type == "for_statement":       # Go: `for _, x := range xs`, `for i := 0; i < n; i++`, `for cond`
        for k in n.named_children:
            if k.type == "range_clause":
                return k.child_by_field_name("right")
            if k.type == "for_clause":
                return k.child_by_field_name("condition")
            if k.type not in BLOCK_TYPES and k.type != "comment" and k.id != (n.child_by_field_name("body") or k).id:
                return k
    return c


def code_hash(lines: list[str]) -> str:
    norm = "\n".join(re.sub(r"\s+", " ", l).strip() for l in lines if l.strip())
    return hashlib.sha1(norm.encode()).hexdigest()[:10]


@dataclass
class Step:
    id: str
    lo: int
    hi: int
    code: str
    inn: list[str]
    out: list[str]
    calls: list[str] = field(default_factory=list)
    kind: str = "statement"          # statement | header | output
    hash: str = ""
    names: list[str] = field(default_factory=list)    # every name on the step, callback parameters too (checks)
    hit: list[str] = field(default_factory=list)      # the names it changes that later steps need
    keys: list[str] = field(default_factory=list)     # keys of a keyed accumulator it changes (`m[k] += x`, `m.set(k, ..)`)
    arm: list[str] = field(default_factory=list)      # the conditions of the branches it is in (an else arm has no header step)


@dataclass
class Func:
    file: str
    name: str
    qual: str                         # Class.method or the name
    lang: str
    lo: int
    hi: int
    params: list[str]
    param_text: str
    node: object = None
    src: bytes = b""


@dataclass
class Value:
    func: Func
    name: str                         # the function's name, or `fn.key`
    out: str                          # the key or name returned ("" for the whole return)
    steps: list[Step]
    inputs: list[str]
    out_at: tuple[int, int]
    helpers: list[str] = field(default_factory=list)
    how: str = ""                     # "" returned, key (of a returned object), local (shown by a view), written (to a column), arg (passed by a caller)
    rows: list[dict] = field(default_factory=list)    # a field written in several arms or behind guards: parsed decision rows
    tag: str = ""                     # `@line` of one of several plain writes of a field in one function


# --- functions of a file ----------------------------------------------------------------------------------------------

def _name_of(node, src: bytes) -> str:
    n = node.child_by_field_name("name")
    if n is not None:
        return text(n, src)
    p = node.parent
    if p is not None and p.type == "variable_declarator":
        n = p.child_by_field_name("name")
        return text(n, src) if n is not None else ""
    return ""


def _params(node, src: bytes) -> tuple[list[str], str]:
    p = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
    if p is None:
        return [], ""
    names = []
    for c in p.named_children if p.type not in IDENT_TYPES else [p]:
        if c.type in ("identifier",):
            names.append(text(c, src))
            continue
        pat = c.child_by_field_name("pattern") or c.child_by_field_name("name") or (c.named_children[0] if c.named_children else None)
        if pat is not None and pat.type == "identifier":
            names.append(text(pat, src))
        elif pat is not None:
            names += [text(i, src) for i in _walk(pat) if i.type in ("identifier", "shorthand_property_identifier_pattern")]
    return [n for n in names if n not in ("self", "cls", "this")], text(p, src)


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def functions(rel: str, data: bytes) -> list[Func]:
    lang = LANG_OF.get(os.path.splitext(rel)[1])
    if not lang:
        return []
    tree = parser(lang).parse(data)
    out = []
    for n in _walk(tree.root_node):
        is_arrow = n.type in ARROW_TYPES and n.parent is not None and n.parent.type == "variable_declarator"
        if n.type not in FUNC_TYPES and not is_arrow:
            continue
        name = _name_of(n, data)
        if not name:
            continue
        body = n.child_by_field_name("body")
        if body is None:
            continue
        cls = ""
        p = n.parent
        while p is not None:
            if p.type in CLASS_TYPES:
                c = p.child_by_field_name("name") or p.child_by_field_name("type")
                cls = text(c, data) if c is not None else ""
                break
            if p.type in FUNC_TYPES or p.type in ARROW_TYPES:
                break
            p = p.parent
        params, ptext = _params(n, data)
        recv = n.child_by_field_name("receiver") if lang == "go" else None
        if recv is not None:              # Go: `func (s *Svc) Calc(..)` is Svc.Calc; the receiver reads like a parameter
            tid = next((text(i, data) for i in _walk(recv) if i.type == "type_identifier"), "")
            cls = tid or cls
            params = [text(i, data) for i in _walk(recv) if i.type == "identifier"][:1] + params
        out.append(Func(rel, name, f"{cls}.{name}" if cls else name, lang, n.start_point[0] + 1, n.end_point[0] + 1,
                        params, ptext, n, data))
    return out


# --- names a statement uses and changes -------------------------------------------------------------------------------

def _root(node, src: bytes) -> str:
    while node is not None and node.type in MEMBER_TYPES | INDEX_TYPES | {"parenthesized_expression", "non_null_expression"}:
        node = obj_of(node) or (node.named_children[0] if node.named_children else None)
    return text(node, src) if node is not None and node.type in IDENT_TYPES | {"self", "this"} else ""


def _dotted(node, src: bytes) -> str:
    """`line.price`, `order.customer.id` cut to two parts; an identifier as it is."""
    t = re.sub(r"\s+", "", text(node, src)).replace("?.", ".").replace("!.", ".")
    parts = [p for p in re.split(r"\.", t) if p]
    if not parts or not all(re.fullmatch(r"[A-Za-z_$][\w$]*", p) for p in parts):
        return ""
    return ".".join(parts[:2]) if parts[0] not in ("self", "this") else ".".join(parts[:2])


def bound(node, src: bytes) -> set[str]:
    """Names bound inside `node`: parameters of callbacks and lambdas, comprehension variables."""
    out: set[str] = set()
    for n in _walk(node):
        if n.type in ARROW_TYPES or n.type == "lambda":
            p = n.child_by_field_name("parameters") or n.child_by_field_name("parameter")
            if p is not None:
                out |= {text(i, src) for i in _walk(p) if i.type in ("identifier", "shorthand_property_identifier_pattern")}
        elif n.type in ("for_in_clause",):
            left = n.child_by_field_name("left")
            if left is not None:
                out |= {text(i, src) for i in _walk(left) if i.type == "identifier"}
    return out


def uses(node, src: bytes, free: bool = True) -> list[str]:
    """Names read: identifiers and two-part member names (`line.price`), no property names, no keywords, no
    method calls (`rows.map`); `free`: without the names bound inside (callback parameters)."""
    out: dict[str, None] = {}
    skip = bound(node, src) if free else set()
    members = MEMBER_TYPES
    for n in _walk(node):
        if n.type in members and (n.parent is None or n.parent.type not in members):
            call = is_callee(n)
            d = "" if call else _dotted(n, src)
            if d:
                if d.split(".")[0] not in (KEYWORDS - {"self", "this"}) and d.split(".")[0] not in skip:
                    out[d] = None
            else:            # a method call or a member of something else: its root name is read
                r = _root(n, src)
                if r and r not in KEYWORDS and r not in skip:
                    out[r] = None
        if n.type in IDENT_TYPES:
            if n.parent is not None and n.parent.type in members:
                continue          # counted with its member name above
            if n.parent is not None and n.parent.type == "method_invocation" and is_callee(n):
                continue          # Java: the method's name, not a name read
            if n.parent is not None and (n.parent.type in RUST_PATHS or (n.parent.type == "tuple_struct_pattern" and n.prev_named_sibling is None)):
                continue          # Rust: a path or type (`Type::ALL`, `Some(x)`'s `Some`, a lifetime), not a name read
            name = text(n, src)
            if name not in KEYWORDS and name not in skip:
                out[name] = None
    return list(out)


def hits(changed, need) -> bool:
    """A statement that changes `changed` matters to `need`: the same name, a field of a needed name, or a needed field
    of a name it replaces."""
    need = set(need)
    for c in changed:
        if c in need:
            return True
        if "." in c and c.split(".")[0] in need:
            return True
        if "." not in c and any(n.startswith(c + ".") for n in need):
            return True
    return False


def changes(node, src: bytes, alias: dict[str, str]) -> list[str]:
    """Root names a statement assigns or changes: declarations, assignments, `x++`, `x.push(..)`, through an alias
    (`const p = totals.get(k); p.paid += 1` changes `totals`)."""
    out: dict[str, None] = {}

    def add(name: str, through: bool = True):
        if name:
            out[name] = None
            if through and name in alias:
                out[alias[name]] = None
    for n in _walk(node):
        if n.type in ("variable_declarator", "var_spec", "const_spec", "let_declaration"):
            nm = n.child_by_field_name("name") or n.child_by_field_name("pattern")
            if nm is not None:
                for i in _walk(nm):
                    if i.type in ("identifier", "shorthand_property_identifier_pattern"):
                        add(text(i, src), False)
        elif n.type in ASSIGN_TYPES:
            for left in targets(n.child_by_field_name("left")):
                if left.type in ("pattern_list", "tuple_pattern", "array_pattern", "object_pattern", "list_pattern"):
                    for i in _walk(left):
                        if i.type in ("identifier", "shorthand_property_identifier_pattern"):
                            add(text(i, src))
                else:
                    d = _dotted(left, src) if left.type in MEMBER_TYPES else ""
                    if d and "." in d:
                        out[d] = None            # a field: `o.total = ...` changes o.total only
                        if d.split(".")[0] in alias:
                            out[alias[d.split(".")[0]]] = None
                    else:
                        add(_root(left, src) or (text(left, src) if left.type == "identifier" else ""),
                            n.type != "short_var_declaration")
        elif n.type in ("update_expression", "inc_statement", "dec_statement"):
            arg = n.child_by_field_name("argument") or (n.named_children[0] if n.named_children else None)
            if arg is not None:
                add(_root(arg, src) or text(arg, src))
        elif n.type in CALL_TYPES:
            name, obj = call_parts(n)
            if name is not None and obj is not None:
                if text(name, src) in MUTATORS:
                    add(_root(obj, src))
            elif name is not None and text(name, src) in REPO_FNS and _dropped(n):
                # `add_to(totals, row)`: a repository function whose result is dropped changes what it is given
                args = n.child_by_field_name("arguments")
                for a in (args.named_children if args is not None else []):
                    add(_root(a, src) or (text(a, src) if a.type == "identifier" else ""))
        elif n.type in ("for_in_statement", "for_statement", "enhanced_for_statement", "for_expression"):
            for v in loop_vars(n, src):
                add(v)
    return list(out)


REPO_FNS: set[str] = set()      # functions of the repository that change a parameter in place (`mutates`), set by the ladder


def mutates(f: "Func", known: set[str] = frozenset()) -> bool:
    """The function changes what it is given: assigns a field or key of a parameter, calls a mutator on it, or hands
    it to a function in `known` (functions found to change their parameters)."""
    params = set(f.params)
    if not params or f.node is None:
        return False
    for n in _walk(f.node):
        if n.type in ASSIGN_TYPES:
            for left in targets(n.child_by_field_name("left")):
                if left.type != "identifier" and _root(left, f.src) in params:
                    return True
        elif n.type in ("update_expression", "inc_statement", "dec_statement"):
            arg = n.child_by_field_name("argument") or (n.named_children[0] if n.named_children else None)
            if arg is not None and arg.type != "identifier" and _root(arg, f.src) in params:
                return True
        elif n.type in CALL_TYPES:
            name, obj = call_parts(n)
            if name is not None and obj is not None:
                if text(name, f.src) in MUTATORS and _root(obj, f.src) in params:
                    return True
            elif name is not None and text(name, f.src) in known:
                args = n.child_by_field_name("arguments")
                if any((_root(a, f.src) or text(a, f.src)) in params for a in (args.named_children if args is not None else [])):
                    return True
    return False


def _dropped(call) -> bool:
    """A call whose result is not used: the whole expression statement (through `await`)."""
    p = call.parent
    while p is not None and p.type in ("await_expression", "parenthesized_expression"):
        p = p.parent
    return p is not None and p.type == "expression_statement"


def keys_of(node, src: bytes, alias: dict[str, str]) -> list[str]:
    """Keys a statement files results under: `m[k] += x`, `m[k].paid += x`, `m.set(k, ..)`, `m[k]++`, or a field of
    an entry taken out by key (`const p = m.get(k); p.paid += x`)."""
    out: dict[str, None] = {}

    def key(idx) -> None:
        if idx is not None and idx.type not in LITERAL_TYPES:
            out[re.sub(r"\s+", " ", text(idx, src)).strip()] = None

    def target(left) -> None:
        cur = left
        while cur is not None and cur.type in MEMBER_TYPES | INDEX_TYPES:
            if cur.type in INDEX_TYPES:
                key(index_of(cur))
                return
            cur = obj_of(cur)
        if cur is not None and cur.type == "identifier" and f"#key:{text(cur, src)}" in alias:
            out[alias[f"#key:{text(cur, src)}"]] = None
    for n in _walk(node):
        op = n.child_by_field_name("operator") if n.type == "assignment_statement" else None
        if n.type in ("augmented_assignment_expression", "augmented_assignment", "compound_assignment_expr") or (op is not None and text(op, src) != "="):
            for left in targets(n.child_by_field_name("left")):
                target(left)
        elif n.type in ("assignment_expression", "assignment", "assignment_statement"):
            for left in targets(n.child_by_field_name("left")):
                if left.type != "identifier":
                    target(left)
        elif n.type in ("update_expression", "inc_statement", "dec_statement"):
            target(n.child_by_field_name("argument") or (n.named_children[0] if n.named_children else None))
        elif n.type in CALL_TYPES:
            name, obj = call_parts(n)
            if obj is not None and name is not None and text(name, src) in ("set", "setdefault", "put", "merge", "compute", "computeIfAbsent"):
                args = n.child_by_field_name("arguments")
                if args is not None and args.named_children:
                    key(args.named_children[0])
    return list(out)


LITERAL_TYPES = {"string", "number", "integer", "float", "template_string", "concatenated_string", "string_literal", "integer_literal",
                 "decimal_integer_literal", "decimal_floating_point_literal", "interpreted_string_literal",
                 "raw_string_literal", "int_literal", "float_literal"}


def calls(node, src: bytes) -> list[str]:
    out: dict[str, None] = {}
    for n in _walk(node):
        if n.type in CALL_TYPES:
            prop, obj = call_parts(n)
            if prop is None:
                continue
            if obj is None:
                out[text(prop, src)] = None
            elif text(obj, src) in ("self", "this"):
                out[text(prop, src)] = None
            elif text(prop, src) not in COMMON_METHODS:
                out["~" + text(prop, src)] = None      # a method of another object: followed only when its name is unique
        elif n.type == "attribute":      # a Python property read on self (`self.balance`)
            obj = n.child_by_field_name("object")
            prop = n.child_by_field_name("attribute")
            if obj is not None and prop is not None and text(obj, src) == "self" and (n.parent is None or n.parent.type != "call"):
                out["." + text(prop, src)] = None
    return list(out)


# --- the statements of a body, as a tree ------------------------------------------------------------------------------

@dataclass
class Stmt:
    node: object
    header: tuple[int, int] | None          # the header lines of a loop or branch, None for a plain statement
    children: list["Stmt"]
    uses: list[str]
    changes: list[str]
    jump: bool
    keys: list[str] = field(default_factory=list)
    hit: list[str] = field(default_factory=list)


def _body_children(node):
    """The statements directly under a loop or branch (through blocks and else / elif / case clauses)."""
    out = []
    for c in node.named_children:
        if c.type in BLOCK_TYPES:
            for cc in c.named_children:
                if cc.type in BLOCK_TYPES:
                    out.extend(_body_children(cc) if cc.type not in ("else_clause", "elif_clause") else [cc])
                else:
                    out.append(cc)
        elif c.type in ("expression_statement", "lexical_declaration", "variable_declaration", "return_statement",
                        "continue_statement", "break_statement", "if_statement", "for_in_statement", "for_statement",
                        "while_statement", "throw_statement", "raise_statement", "try_statement"):
            out.append(c)
    return out


def _header_end(node) -> int:
    """Last line of a loop or branch header: the line before its first body statement, at least the first line."""
    first = node.start_point[0] + 1
    body = node.child_by_field_name("body") or node.child_by_field_name("consequence")
    if body is None:
        return first
    ks = kids(body)
    start = ks[0].start_point[0] + 1 if ks else body.start_point[0] + 1
    lead = [k.start_point[0] + 1 for k in _walk(node) if k.type == "comment" and first < k.start_point[0] + 1 < start]
    if lead:              # comments between the header and the first statement are not the header
        start = min(lead)
    return max(first, start - 1) if start > first else first


def _alias(c, src: bytes, alias: dict[str, str]) -> None:
    """`const p = totals.get(k)`, `p = totals[k]`: changing `p` changes `totals`."""
    for d in _walk(c):
        if d.type not in ("variable_declarator", "assignment", "short_var_declaration", "var_spec", "assignment_statement",
                          "let_declaration"):
            continue
        nm = one(d.child_by_field_name("name") or d.child_by_field_name("left") or d.child_by_field_name("pattern"))
        val = one(d.child_by_field_name("value") or d.child_by_field_name("right"))
        if nm is None or val is None or nm.type != "identifier":
            continue
        r, k = "", None
        if val.type in CALL_TYPES:
            prop, obj = call_parts(val)
            if obj is not None and prop is not None and text(prop, src) == "get":
                r = _root(obj, src)
                args = val.child_by_field_name("arguments")
                k = args.named_children[0] if args is not None and args.named_children else None
        elif val.type in INDEX_TYPES:
            r = _root(val, src)
            k = index_of(val)
        if r:
            alias[text(nm, src)] = r
            if k is not None and k.type not in ("string", "number", "integer", "string_literal", "decimal_integer_literal",
                                                "interpreted_string_literal", "int_literal"):
                alias[f"#key:{text(nm, src)}"] = re.sub(r"\s+", " ", text(k, src)).strip()


def statements(block, src: bytes, alias: dict[str, str]) -> list[Stmt]:
    out = []
    for c in block.named_children:
        if c.type == "comment":
            continue
        if c.type == "statement_list":          # Go: a block holds its statements in a list
            out.extend(statements(c, src, alias))
            continue
        if c.type == "expression_statement" and len(c.named_children) == 1 and \
                c.named_children[0].type in LOOP_TYPES | BRANCH_TYPES and c.named_children[0].type.endswith("_expression"):
            c = c.named_children[0]             # Rust: `if x { .. }` / `for .. { .. }` as a statement
        if c.type in ("lexical_declaration", "variable_declaration", "expression_statement", "local_variable_declaration",
                      "short_var_declaration", "var_declaration", "assignment_statement", "let_declaration"):
            _alias(c, src, alias)
        compound = c.type in LOOP_TYPES or c.type in BRANCH_TYPES
        if compound and c.end_point[0] > c.start_point[0]:
            ks = statements_of_compound(c, src, alias)
            cond = header_cond(c)
            hu = uses(cond, src) if cond is not None else []
            hc = loop_vars(c, src) if c.type in LOOP_TYPES else []
            out.append(Stmt(c, (c.start_point[0] + 1, _header_end(c)), ks, list(dict.fromkeys(hu)), hc,
                            any(k.jump for k in ks)))
        else:
            jump = c.type in JUMP_TYPES or (compound and any(n.type in JUMP_TYPES for n in _walk(c)))
            out.append(Stmt(c, None, [], uses(c, src), changes(c, src, alias), jump, keys_of(c, src, alias)))
    return out


CLAUSE_TYPES = {"else_clause", "elif_clause", "except_clause", "finally_clause", "catch_clause", "switch_body", "match_block",
                "switch_case", "switch_default", "case_clause", "switch_block", "switch_block_statement_group",
                "switch_rule", "expression_case", "default_case", "type_case", "communication_case", "finally_clause"}


def statements_of_compound(node, src: bytes, alias: dict[str, str]) -> list[Stmt]:
    skip = {x.id for x in (node.child_by_field_name(f) for f in ("condition", "left", "right", "value", "subject",
                                                                  "initializer", "increment", "parameter", "init",
                                                                  "update", "name", "type")) if x is not None}
    out = []
    if node.type == "match_arm":            # Rust: the arm's value is its body (a block or one expression)
        v = node.child_by_field_name("value")
        if v is not None:
            out.extend(statements(v, src, alias) if v.type in BLOCK_TYPES else statements(_wrap(v), src, alias))
        return out
    for c in node.named_children:
        if c.id in skip or c.type == "comment":
            continue
        if c.type in CLAUSE_TYPES or c.type == "match_arm":
            out.extend(statements_of_compound(c, src, alias))
        elif c.type in BLOCK_TYPES:
            out.extend(statements(c, src, alias))
        elif c.type.endswith(("statement", "declaration")) or c.type in BRANCH_TYPES | LOOP_TYPES:
            out.extend(statements(_wrap(c), src, alias))
    return out


class _wrap:
    """One node seen as a block of one statement."""
    type = "block"

    def __init__(self, n):
        self.named_children = [n]


# --- slicing ----------------------------------------------------------------------------------------------------------

def _changed_inside(s: Stmt) -> set[str]:
    out = set(s.changes)
    for k in s.children:
        out |= _changed_inside(k)
    return out


def _keep(stmts: list[Stmt], need: set[str], kept: list[tuple[Stmt, bool]], in_loop: bool) -> set[str]:
    """Walk back over `stmts`: keep those that change a needed name (and the jumps inside a kept loop); return the names
    still needed before them."""
    for s in reversed(stmts):
        if s.header is None:
            hit = hits(s.changes, need)
            if hit or (in_loop and s.jump):
                s.hit = [c for c in s.changes if hits([c], need)]
                kept.append((s, False))
                need = (need - (set(s.changes) - set(s.uses))) | set(s.uses) if hit else need | set(s.uses)
            continue
        changed = _changed_inside(s)
        if not hits(changed, need):
            continue
        sub: list[tuple[Stmt, bool]] = []
        loop = s.node.type in LOOP_TYPES
        inner = _keep(s.children, set(need), sub, in_loop or loop)
        if loop:                     # a loop's body runs again: what it needs at its top is needed by its own changes too
            inner = _keep(s.children, inner | need, [], True) | inner
        kept.extend(sub)
        if s.node.type != "try_statement":          # `try:` decides nothing; its body's statements are the steps
            kept.append((s, True))
        need = (need | inner | set(s.uses)) - set(s.changes)
    return need


def _lines(src: bytes, lo: int, hi: int) -> list[str]:
    ls = src.decode("utf-8", "replace").splitlines()
    return ls[lo - 1:hi]


def _step(f: Func, s: Stmt, is_header: bool, i: int) -> Step:
    if is_header:
        lo, hi = s.header
    else:
        lo, hi = s.node.start_point[0] + 1, s.node.end_point[0] + 1
    code = _lines(f.src, lo, hi)
    inn = s.uses if is_header else [u for u in s.uses]
    out = s.changes
    st = Step(f"s{i}", lo, hi, "\n".join(code), list(dict.fromkeys(inn)), list(out),
              calls=calls(s.node, f.src) if not is_header else [],
              kind="header" if is_header else ("output" if s.node.type in RET_TYPES else "statement"))
    if is_header:
        cond = s.node.child_by_field_name("condition") or s.node.child_by_field_name("right")
        st.calls = calls(cond, f.src) if cond is not None else []
        st.names = uses(cond, f.src, False) + s.changes if cond is not None else list(s.changes)
    else:
        st.names = uses(s.node, f.src, False)
    st.hash = code_hash(code)
    if not is_header:
        st.hit, st.keys = list(s.hit), list(s.keys)
        st.arm = _else_arm(s.node, f.node, f.src) if f.node is not None else []
    return st


def _return_nodes(f: Func):
    body = f.node.child_by_field_name("body")
    out = []
    for n in _walk(body):
        if n.type in RET_TYPES:
            p = n.parent
            while p is not None and p.id != f.node.id and p.type not in FUNC_TYPES and p.type not in ARROW_TYPES:
                p = p.parent
            if p is not None and p.id == f.node.id:
                out.append(n)
    if body is not None and body.type not in BLOCK_TYPES and not out:      # `(a) => a + b`
        out.append(body)
    if f.lang == "rust" and body is not None and body.type in BLOCK_TYPES:     # Rust: the block's last expression
        out += _tails(body)
    return out


def _tails(node) -> list:
    """Rust: the expressions a block evaluates to: its last expression (no `;`), through the arms of an `if` or `match`."""
    if node.type in BLOCK_TYPES:
        ks = [k for k in node.named_children if k.type not in ("comment", "line_comment", "block_comment")]
        if not ks or ks[-1].type in ("expression_statement", "let_declaration", "empty_statement", "function_item") \
                or node.text.rstrip().endswith(b";}"):
            return []
        return _tails(ks[-1])
    if node.type == "if_expression":
        out = _tails(node.child_by_field_name("consequence")) if node.child_by_field_name("consequence") is not None else []
        alt = node.child_by_field_name("alternative")
        if alt is not None:
            for c in alt.named_children:
                out += _tails(c)
        return out
    if node.type == "match_expression":
        out = []
        body = node.child_by_field_name("body")
        for arm in (body.named_children if body is not None else []):
            v = arm.child_by_field_name("value") if arm.type == "match_arm" else None
            if v is not None:
                out += _tails(v) if v.type in BLOCK_TYPES | {"if_expression", "match_expression"} else [v]
        return out
    if node.type in ("return_expression", "macro_invocation") or node.type in LOOP_TYPES:
        return []
    return [node]


def _outputs(f: Func) -> list[tuple[str, object, list[str]]]:
    """(key, node, names it needs) per output: one per key of a returned object or dict and per name of a returned
    tuple (the last return), else one for the whole return value."""
    rets = _return_nodes(f)
    if not rets:
        return []
    last = rets[-1]
    expr = last.named_children[0] if last.type in RET_TYPES and last.named_children else last
    if f.lang == "rust" and expr is not None and expr.type == "call_expression" and \
            text(expr.child_by_field_name("function"), f.src) in ("Ok", "Some") and len(expr.child_by_field_name("arguments").named_children) == 1:
        expr = expr.child_by_field_name("arguments").named_children[0]         # `Ok(Total { .. })`: the struct
    while expr is not None and expr.type in ("parenthesized_expression",):
        expr = expr.named_children[0] if expr.named_children else None
    if expr is None:
        return []
    src = f.src
    if any(n.type in JSX_TYPES for n in _walk(expr)):
        # a view: its values are the locals it works out with a sum, count or tally (shown in the markup)
        out = []
        pats = rules()["seed"]["ts"]
        for c in f.node.child_by_field_name("body").named_children:
            if c.type != "lexical_declaration" or not any(re.search(p, text(c, src)) for p in pats):
                continue
            for d in c.named_children:
                nm = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                if nm is not None and nm.type == "identifier":
                    out.append((text(nm, src), d, [text(nm, src)], "local"))
        return out
    if expr.type in ("object", "dictionary") and len(rets) == 1:
        out = []
        for p in expr.named_children:
            if p.type == "shorthand_property_identifier":
                out.append((text(p, src), p, [text(p, src)]))
            elif p.type == "pair":
                k = p.child_by_field_name("key")
                v = p.child_by_field_name("value")
                if k is not None and v is not None:
                    out.append((text(k, src).strip("'\""), p, uses(v, src), "key"))
        return [o if len(o) == 4 else (*o, "key") for o in out]
    if f.lang == "rust" and expr.type == "struct_expression" and len(rets) == 1:
        # `Total { amount, fees: f + g }`: one value per field
        out = []
        body = expr.child_by_field_name("body")
        for p in (body.named_children if body is not None else []):
            if p.type == "shorthand_field_initializer":
                out.append((text(p, src), p, [text(p, src)], "key"))
            elif p.type == "field_initializer":
                k, v = p.child_by_field_name("field"), p.child_by_field_name("value")
                if k is not None and v is not None:
                    out.append((text(k, src), p, uses(v, src), "key"))
        if out:
            return out
    if f.lang == "go" and expr.type == "expression_list" and expr.named_children:
        # `return Result{Ok: ok, Msg: msg}, nil`: one value per field of the returned struct (earlier returns are exits)
        first = expr.named_children[0]
        while first.type == "unary_expression" and first.named_children:          # `&Result{..}`
            first = first.named_children[-1]
        lit = first.child_by_field_name("body") if first.type == "composite_literal" else None
        keyed = [p for p in (lit.named_children if lit is not None else []) if p.type == "keyed_element"]
        if keyed:
            out = []
            for p in keyed:
                k, v = p.child_by_field_name("key"), p.child_by_field_name("value")
                if k is None and len(p.named_children) == 2:
                    k, v = p.named_children
                if k is not None and v is not None:
                    out.append((text(k, src), p, uses(v, src), "key"))
            return out
    if expr.type in ("expression_list", "tuple") and len(rets) == 1 and all(c.type == "identifier" for c in expr.named_children):
        return [(text(c, src), c, [text(c, src)], "key") for c in expr.named_children]
    return [("", None, [], "")]


_STR_RX = re.compile(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`[^`]*`)""")


def cond_sql(code: str) -> str:
    """A condition as written, in SQL words: `===` is `=`, `!==` is `<>`, `&&` / `and` AND, `||` / `or` OR, `!` / `not`
    NOT, a comparison with null / None / nil IS [NOT] NULL. A strict comparison with undefined says what the code says
    (`x !== undefined` is `x <> undefined`: absent, not null); a loose one (`!= undefined`) also takes null, so IS NULL.
    Names and literals stay as they are."""
    code = code.strip()
    while code.startswith("(") and code.endswith(")") and _balanced(code[1:-1]):
        code = code[1:-1].strip()
    parts = _STR_RX.split(code)
    for i in range(0, len(parts), 2):
        p = re.sub(r"\s+", " ", parts[i])
        p = re.sub(r"\s*!==\s*undefined\b", " <> undefined", p)
        p = re.sub(r"\s*===\s*undefined\b", " = undefined", p)
        p = re.sub(r"\s*(?:!==?|\bis not\b)\s*(?:null|undefined|None|nil)\b", " IS NOT NULL", p)
        p = re.sub(r"\s*(?:===?|\bis\b)\s*(?:null|undefined|None|nil)\b", " IS NULL", p)
        p = re.sub(r"\s*!==?\s*", " <> ", p)
        p = re.sub(r"\s*(?<![<>=!])===?(?!=)\s*", " = ", p)
        p = re.sub(r"\s*&&\s*|\s+\band\b\s+", " AND ", p)
        p = re.sub(r"\s*\|\|\s*|\s+\bor\b\s+", " OR ", p)
        p = re.sub(r"!(?!=)\s*|\bnot\s+", "NOT ", p)
        parts[i] = p
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _balanced(s: str) -> bool:
    d = 0
    for ch in s:
        d += {"(": 1, ")": -1}.get(ch, 0)
        if d < 0:
            return False
    return d == 0


def negate(c: str) -> str:
    if c.startswith("NOT ") and re.fullmatch(r"NOT [\w$.]+(?:\(\))?", c):
        return c[4:]
    return f"NOT {c}" if re.fullmatch(r"[\w$.]+(?:\([^()]*\))?", c) else f"NOT ({c})"


JUMP_WORD = {"return_statement": "return", "throw_statement": "throw", "raise_statement": "raise",
             "continue_statement": "continue", "break_statement": "break", "return_expression": "return",
             "continue_expression": "continue", "break_expression": "break"}


def _jump_then(node, src: bytes) -> str:
    w = JUMP_WORD[node.type]
    if w in ("raise", "throw"):
        m = re.match(r"\s*(?:raise|throw)\s+(?:new\s+)?([\w$.]+)", text(node, src))
        return f"{w} {m.group(1)}" if m else w
    return w


def _guard_jump(n):
    """An `if` with no else whose arm ends in a jump (`if (!x) return`, `if cond: raise E(..)`): that jump."""
    if n.type not in IF_TYPES or n.child_by_field_name("alternative") is not None:
        return None
    cons = n.child_by_field_name("consequence")
    if cons is None:
        return None
    ks = kids(cons)
    return ks[-1] if ks and ks[-1].type in JUMP_WORD else None


def _cond_of(n, src: bytes) -> str:
    c = n.child_by_field_name("condition")
    return cond_sql(text(c, src)) if c is not None else ""


def _arm(parent, child, src: bytes) -> list[str]:
    """The conditions under which `child`, a direct child of `parent`, runs ([] when `parent` is no branch)."""
    if parent.type in IF_TYPES:
        cond = _cond_of(parent, src)
        cons = parent.child_by_field_name("consequence")
        if cons is not None and cons.id == child.id:
            return [cond]
        out = [negate(cond)]
        for alt in parent.children_by_field_name("alternative"):
            if alt.type == "elif_clause":
                if alt.id == child.id:
                    return out + [_cond_of(alt, src)]
                out.append(negate(_cond_of(alt, src)))
            elif alt.id == child.id:
                return out
        return out if child.type in ("else_clause", "elif_clause") else []
    if parent.type == "ternary_expression":
        cond = _cond_of(parent, src)
        cons, alt = parent.child_by_field_name("consequence"), parent.child_by_field_name("alternative")
        if cons is not None and cons.id == child.id:
            return [cond]
        return [negate(cond)] if alt is not None and alt.id == child.id else []
    if parent.type == "conditional_expression" and len(parent.named_children) == 3:      # `a if cond else b`
        a, c, b = parent.named_children
        cond = cond_sql(text(c, src))
        return [cond] if a.id == child.id else ([negate(cond)] if b.id == child.id else [])
    if parent.type in ("switch_case", "switch_default"):
        sw = parent.parent.parent if parent.parent is not None else None
        subj = sw.child_by_field_name("value") if sw is not None else None
        subj_t = cond_sql(text(subj, src)) if subj is not None else "?"
        if parent.type == "switch_default":
            return [f"{subj_t} matches no other case"]
        v = parent.child_by_field_name("value")
        return [f"{subj_t} = {text(v, src)}"] if v is not None and v.id != child.id else []
    if parent.type in ("switch_block_statement_group", "switch_rule"):          # Java
        sw = parent.parent.parent if parent.parent is not None else None
        subj = sw.child_by_field_name("condition") if sw is not None else None
        subj_t = cond_sql(text(subj, src)) if subj is not None else "?"
        labels = [l for l in parent.named_children if l.type == "switch_label"]
        if child.type == "switch_label":
            return []
        vals = [re.sub(r"^\s*case\s+", "", text(l, src)).strip() for l in labels]
        if any(v == "default" for v in vals) or not vals:
            return [f"{subj_t} matches no other case"]
        return [f"{subj_t} IN ({', '.join(vals)})" if len(vals) > 1 else f"{subj_t} = {vals[0]}"]
    if parent.type == "match_arm":          # Rust
        mt = parent.parent.parent if parent.parent is not None else None
        subj = mt.child_by_field_name("value") if mt is not None else None
        pat = parent.child_by_field_name("pattern")
        if pat is None or (child.id == pat.id):
            return []
        subj_t = cond_sql(text(subj, src)) if subj is not None else "?"
        pt = re.sub(r"\s+", " ", text(pat, src)).strip()
        return [f"{subj_t} matches no other case"] if pt == "_" else [f"{subj_t} matches {pt}"]
    if parent.type in ("expression_case", "default_case"):          # Go
        sw = parent.parent
        subj = sw.child_by_field_name("value") if sw is not None else None
        subj_t = cond_sql(text(subj, src)) if subj is not None else "TRUE"
        if parent.type == "default_case":
            return [f"{subj_t} matches no other case"]
        v = parent.child_by_field_name("value")
        if v is None or v.id == child.id:
            return []
        vals = [text(x, src) for x in v.named_children] or [text(v, src)]
        if subj is None:            # `switch { case a > 1: }`
            return [cond_sql(" OR ".join(vals))]
        return [f"{subj_t} IN ({', '.join(vals)})" if len(vals) > 1 else f"{subj_t} = {vals[0]}"]
    return []


def _else_arm(n, fnode, src: bytes) -> list[str]:
    """When `n` sits in the else (or elif) arm of its nearest `if`: the conditions of that arm; else []."""
    child, p = n, n.parent
    while p is not None and p.id != fnode.id:
        if p.type in IF_TYPES:
            cons = p.child_by_field_name("consequence")
            return [] if cons is not None and cons.id == child.id else [c for c in _arm(p, child, src) if c]
        if p.type in LOOP_TYPES or p.type in FUNC_TYPES or p.type in ARROW_TYPES:
            return []
        child, p = p, p.parent
    return []


def path_conds(n, fnode, src: bytes) -> list[str]:
    conds: list[str] = []
    child, p = n, n.parent
    while p is not None and p.id != fnode.id:
        conds = _arm(p, child, src) + conds
        child, p = p, p.parent
    return [c for c in conds if c]


def reached_when(n, fnode, src: bytes) -> list[str]:
    return [c for c, _ in reached_when_at(n, fnode, src)]


def reached_when_at(n, fnode, src: bytes) -> list[tuple[str, int]]:
    """The conditions under which `n` runs, each with the line it is on (0: the branch `n` is in): the branches it is in,
    and NOT the condition of every guard before it that leaves (`if (x.refund) return 0` above it: NOT x.refund)."""
    out: list[tuple[str, int]] = []
    child, p = n, n.parent
    while p is not None and p.id != fnode.id:
        if p.type in BLOCK_TYPES or (fnode.child_by_field_name("body") is not None and p.id == fnode.child_by_field_name("body").id):
            for sib in p.named_children:
                if sib.start_byte >= child.start_byte:
                    break
                j = _guard_jump(sib)
                if j is not None and j.type in EXIT_TYPES | {"continue_statement"}:
                    out.append((negate(_cond_of(sib, src)), sib.start_point[0] + 1))
        child, p = p, p.parent
    return out + [(c, 0) for c in path_conds(n, fnode, src)]


def written_rows(f: Func, nodes: list) -> tuple[list[dict], list[str]]:
    """Decision rows of a field written in several places or behind guards, in source order: every early exit before a
    write (`if not user: return`, `if locked: raise ValueError`) and every write, each with the conditions on its path
    (an else arm as NOT of the conditions before it). Also the names the conditions read."""
    from .model import at
    src, rows, seen, need = f.src, [], set(), []
    for wn in nodes:
        child, p = wn, wn.parent
        while p is not None and p.id != f.node.id:
            if p.type in BLOCK_TYPES or p.type == f.node.child_by_field_name("body").type:
                for sib in p.named_children:
                    if sib.start_byte >= child.start_byte:
                        break
                    j = _guard_jump(sib)
                    if j is None or sib.id in seen or any(sib.start_byte <= w.start_byte < sib.end_byte for w in nodes):
                        continue
                    seen.add(sib.id)
                    cond = sib.child_by_field_name("condition")
                    need += uses(cond, src) if cond is not None else []
                    rows.append({"when": path_conds(sib, f.node, src) + [_cond_of(sib, src)], "then": _jump_then(j, src),
                                 "at": at(f.file, sib.start_point[0] + 1, j.end_point[0] + 1), "found": "parsed",
                                 "line": sib.start_point[0] + 1})
            if p.type in ("if_statement", "if_expression", "elif_clause", "switch_case"):
                cond = p.child_by_field_name("condition") or p.child_by_field_name("value")
                need += uses(cond, src) if cond is not None else []
            child, p = p, p.parent
        right = wn.child_by_field_name("right") if wn.type != "expression_statement" else \
            (wn.named_children[0].child_by_field_name("right") if wn.named_children else None)
        rhs = re.sub(r"\s+", " ", text(right, src)).strip() if right is not None else re.sub(r"\s+", " ", text(wn, src))
        rhs = re.sub(r",?\s*\)", ")", re.sub(r"\(\s+", "(", rhs))
        rows.append({"when": path_conds(wn, f.node, src), "then": rhs[:160], "at": at(f.file, wn.start_point[0] + 1, wn.end_point[0] + 1),
                     "found": "parsed", "line": wn.start_point[0] + 1})
    rows.sort(key=lambda r: r.pop("line"))
    return rows, list(dict.fromkeys(need))


def _written(f: Func, columns: set[str]) -> list[tuple[str, object, list[str], str]]:
    """Assignments of a worked-out value to a stored column (`o.total_cents = convert(...)`): one output per column,
    with every statement of the function that writes it."""
    out: dict[str, tuple] = {}
    for n in _walk(f.node.child_by_field_name("body")):
        if n.type not in ("assignment", "assignment_expression", "assignment_statement"):
            continue
        left, right = one(n.child_by_field_name("left")), one(n.child_by_field_name("right"))
        if left is None or right is None or left.type not in MEMBER_TYPES:
            continue
        prop = prop_of(left)
        if prop is None or text(prop, f.src) not in columns:
            continue
        stmt = n.parent if n.parent is not None and n.parent.type == "expression_statement" else n
        computed = any(x.type in COMPUTE_TYPES for x in _walk(right))
        col = text(prop, f.src)
        have = out.setdefault(col, (col, [], [], "written", [False]))
        have[1].append(stmt)
        have[2].extend(u for u in uses(right, f.src) if u not in have[2])
        have[4][0] = have[4][0] or computed
    # a column only copied into (`o.x = y` everywhere) is a `sets` link, not a value
    return [o[:4] for o in out.values() if o[4][0]]


def _find(stmts: list[Stmt], node_id: int) -> Stmt | None:
    for s in stmts:
        if s.node.id == node_id:
            return s
        got = _find(s.children, node_id)
        if got is not None:
            return got
    return None


def values_of(f: Func, follow_calls: set[str], outputs: list | None = None) -> list[Value]:
    body = f.node.child_by_field_name("body")
    if body is None:
        return []
    alias: dict[str, str] = {}
    stmts = statements(body, f.src, alias) if body.type in BLOCK_TYPES else []
    out = []
    todo = list(outputs if outputs is not None else _outputs(f))
    while todo:
        key, node, need, how = todo.pop(0)
        kept: list[tuple[Stmt, bool]] = []
        steps: list[Step] = []
        rows: list[dict] = []
        tag = ""
        if how == "written@":          # one of several plain writes of the field: told apart by its line
            how, tag = "written", f"@{node[0].start_point[0] + 1}"
        if how == "written":
            nodes = node if isinstance(node, list) else [node]
            rows, cond_need = written_rows(f, nodes)
            # writes behind a condition or a guard: parsed rows, the model gets the rest; plain writes: one value each
            decide = any(r["when"] for r in rows)
            if len(nodes) > 1 and not any(path_conds(wn, f.node, f.src) for wn in nodes):
                for wn in reversed(nodes):
                    right = (wn.named_children[0] if wn.type == "expression_statement" and wn.named_children else wn).child_by_field_name("right")
                    if right is not None and any(x.type in COMPUTE_TYPES for x in _walk(right)):
                        todo.insert(0, (key, [wn], uses(right, f.src), "written@"))      # a plain copy is a `sets` link only
                continue
            if not decide:
                rows = []
            need = list(need) + (cond_need if decide else [])
            line = min(n.start_point[0] + 1 for n in nodes)
            for wn in nodes:
                target = _find(stmts, wn.id)
                if target is not None and not decide:
                    kept.append((target, False))
                p = wn.parent
                while p is not None and p.id != f.node.id:
                    if p.type in LOOP_TYPES or (p.type in BRANCH_TYPES and not decide):
                        s = _find(stmts, p.id)
                        if s is not None and s.header is not None and (s, True) not in kept:
                            kept.append((s, True))
                            need = list(need) + s.uses
                    p = p.parent
            before = [s for s in stmts if (s.header or (s.node.start_point[0] + 1,))[0] < line and s.node.end_point[0] + 1 < line
                      and not (decide and _guard_jump(s.node) is not None)]
            _keep(before, set(need), kept, False)
            out_at = (line, max(n.end_point[0] + 1 for n in nodes))
        elif how == "arg":
            # what a caller hands the value's function: the statements before the call that make its arguments
            line = node.start_point[0] + 1
            _keep(_before(stmts, line), set(need), kept, False)
            out_at = (line, node.end_point[0] + 1)
        elif how == "local":
            line = node.end_point[0] + 1
            _keep([s for s in stmts if s.node.start_point[0] + 1 <= line], set(need), kept, False)
            out_at = (node.start_point[0] + 1, line)
        elif key == "":
            # the whole return value: every return statement is an output, kept with what it needs; an early return
            # under a condition is a parsed row, and a guard that only returns is not a step
            rets = _return_nodes(f)
            need_all: set[str] = set()
            for r in rets:
                need_all |= set(uses(r, f.src))
            ret_ids = {r.id for r in rets}
            top = [s for s in stmts]
            _keep_with_returns(top, need_all, kept, ret_ids)
            rows, guards = exit_rows(f, rets[-1] if rets else None)
            kept = [k for k in kept if not any(g.start_byte <= k[0].node.start_byte and k[0].node.end_byte <= g.end_byte for g in guards)]
            if body.type not in BLOCK_TYPES:          # an arrow function with an expression body
                lo, hi = body.start_point[0] + 1, body.end_point[0] + 1
                code = _lines(f.src, lo, hi)
                steps.append(Step("s1", lo, hi, "\n".join(code), uses(body, f.src), [], calls(body, f.src), "output", code_hash(code),
                                  uses(body, f.src, False)))
            out_at = (rets[-1].start_point[0] + 1, rets[-1].end_point[0] + 1)
        else:
            _keep(stmts[:-1] if stmts and stmts[-1].node.type in RET_TYPES else stmts, set(need), kept, False)
            out_at = (node.start_point[0] + 1, node.end_point[0] + 1)
            if how == "key":            # an earlier return or raise under a condition: the object is not returned
                rets = _return_nodes(f)
                rows, _ = exit_rows(f, rets[-1] if rets else None)
        order = sorted(kept, key=lambda k: ((k[0].header or (k[0].node.start_point[0] + 1,))[0], not k[1]))
        seen = set()
        for s, hdr in order:
            if (id(s), hdr) in seen:
                continue
            seen.add((id(s), hdr))
            steps.append(_step(f, s, hdr, len(steps) + 1))
        if how == "key":
            code = _lines(f.src, *out_at)
            steps.append(Step(f"s{len(steps) + 1}", out_at[0], out_at[1], "\n".join(code), need, [key],
                              calls(node, f.src), "output", code_hash(code), uses(node, f.src, False)))
        for i, s in enumerate(steps):
            s.id = f"s{i + 1}"
        changed = {c for s in steps for c in s.out}
        inputs = [p for p in f.params if any(p == u or u.startswith(p + ".") for s in steps for u in s.inn)]
        inputs += sorted({u for s in steps for u in s.inn if u.startswith(("self.", "this.")) and u.split(".")[0] not in changed})
        helpers = sorted({c for s in steps for c in s.calls if c.lstrip(".~") in follow_calls and c.lstrip(".~") != f.name})
        out.append(Value(f, f"{f.qual}.{key}" if key else f.qual, key, steps, inputs, out_at, helpers, how, rows, tag))
    return out


EXIT_TYPES = {"return_statement", "throw_statement", "raise_statement", "return_expression"}


def exit_rows(f: Func, final) -> tuple[list[dict], list]:
    """Early exits of a returned value, as parsed decision rows: every return, throw or raise under a condition, not in a
    loop, a nested function or an error handler, other than `final` (the last return). `if (rows.size === 0) return []`
    is WHEN rows.size = 0 THEN return []. Also the guards that do nothing else (an `if` whose arm is only the exit)."""
    from .model import at
    rows, guards = [], []
    body = f.node.child_by_field_name("body")
    for n in _walk(body) if body is not None else []:
        if n.type not in EXIT_TYPES or (final is not None and n.id == final.id):
            continue
        p, ok, branch = n.parent, True, None
        while p is not None and p.id != f.node.id:
            if p.type in FUNC_TYPES or p.type in ARROW_TYPES or p.type in LOOP_TYPES or p.type in (
                    "lambda", "catch_clause", "except_clause", "finally_clause"):
                ok = False
                break
            if branch is None and (p.type in BRANCH_TYPES or p.type in CLAUSE_TYPES or p.type == "ternary_expression"):
                branch = p
            p = p.parent
        conds = path_conds(n, f.node, f.src) if ok else []
        if not conds:
            continue
        then = _jump_then(n, f.src) if n.type not in RET_TYPES else re.sub(r"\s+", " ", text(n, f.src)).strip().rstrip(";")
        lo = (branch or n).start_point[0] + 1
        rows.append({"when": conds, "then": then[:160], "at": at(f.file, lo, n.end_point[0] + 1), "found": "parsed"})
        g = n.parent
        while g is not None and g.type in BLOCK_TYPES:
            g = g.parent
        if g is not None and g.type in IF_TYPES and _guard_jump(g) is not None and _guard_jump(g).id == n.id \
                and len(kids(g.child_by_field_name("consequence"))) == 1:
            guards.append(g)
    return rows, guards


def _before(stmts: list[Stmt], line: int) -> list[Stmt]:
    """The statements that run before `line`, in order: those ending above it, and inside the branch or loop that holds
    it, the ones above it there (its condition is said apart, as WHEN)."""
    out = []
    for s in stmts:
        if s.node.end_point[0] + 1 < line:
            out.append(s)
        elif s.node.start_point[0] + 1 < line and s.children:
            out.extend(_before(s.children, line))
    return out


def _keep_with_returns(stmts: list[Stmt], need: set[str], kept: list, ret_ids: set) -> set[str]:
    """As _keep, with every return of the function kept as an output (early returns are part of the value)."""
    for s in reversed(stmts):
        if s.header is None:
            if any(n.id in ret_ids for n in _walk(s.node)):
                kept.append((s, False))
                need |= set(s.uses)
                continue
            if hits(s.changes, need):
                s.hit = [c for c in s.changes if hits([c], need)]
                kept.append((s, False))
                need = (need - (set(s.changes) - set(s.uses))) | set(s.uses)
            continue
        has_ret = any(n.id in ret_ids for n in _walk(s.node))
        changed = _changed_inside(s)
        if not hits(changed, need) and not has_ret:
            continue
        sub: list = []
        loop = s.node.type in LOOP_TYPES
        inner = _keep_with_returns(s.children, set(need), sub, ret_ids)
        if loop:
            inner = _keep(s.children, inner | need, [], True) | inner
            sub2: list = []
            _keep(s.children, inner | need, sub2, True)
            have = {id(x[0]) for x in sub}
            sub.extend(x for x in sub2 if id(x[0]) not in have)
        kept.extend(sub)
        if s.node.type != "try_statement":          # `try:` decides nothing; its body's statements are the steps
            kept.append((s, True))
        need = (need | inner | set(s.uses)) - set(s.changes)
    return need


# --- seeds: functions that work a value out of rows -------------------------------------------------------------------

def is_seed(f: Func, r: dict) -> bool:
    body = text(f.node, f.src)
    lang = f.lang if f.lang in ("python", "java", "go", "rust") else "ts"
    pats = r["seed"].get(lang) or []
    return any(re.search(p, body) for p in pats) and bool(_return_nodes(f))
