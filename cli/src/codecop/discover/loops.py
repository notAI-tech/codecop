"""Loops above a query: `loop_context`.

`in_loop` on a site says the loop is in the same function as the query. A query that runs once per item is
more often called from a loop in a caller. This module looks for those loops in the call graph `origins`
builds, and says what each one is.

Two passes:

  scan     every source file once: its loops, the callbacks of iterator methods (`xs.map(x => ...)`,
           `.for_each(|x| ...)`, `.forEach(x -> ...)`), and every call made inside one, by the name called.
           An edge caller -> callee of the call graph is "in a loop" when the caller calls that name inside
           a loop of its own body.
  detail   only for the loops a site's paths pass through: the loop's kind, what it iterates over and where
           that comes from (another query's result is the N+1 signature), and whether anything derived from
           the loop variable reaches the query (names followed through assignments and call arguments).

Per site: `loop_context` (every loop found within `loop_depth` caller hops, nearest first, `loop_count` the
full number, `loop_depth` the deepest nesting on one path), and on each listed origin the loops its own path
passes through. `in_loop` keeps its meaning.

What is read is syntax. A kind is told from the shape of the loop and the words in it, so it is a label with
a basis, not a proof: `kind_basis` says which rule gave it.
"""

from __future__ import annotations

import bisect
import re
import sys
import time
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass, fields, replace

from tree_sitter import Node, Parser, Query, QueryCursor


@dataclass
class Settings:
    """Limits of the loop search. Each is a key of `[discover.origins]` (or `[discover]`) in codecop.toml."""

    loops: int = 1                  # 0 turns the whole pass off
    loop_depth: int = 10            # caller hops searched for a loop (the walk itself stops at `max_depth`)
    max_loops: int = 12             # loops listed per site (`loop_count` has the full number)
    loop_driver_depth: int = 4      # hops down from the call that feeds a loop to the query behind it
    loop_driver_nodes: int = 300    # functions visited on that way down
    loop_parse_cache: int = 64      # parsed files kept while loops are described
    loop_text_chars: int = 120      # length of the source excerpts in the output
    max_origins: int = 5            # read from the origins settings: paths are kept for the origins listed

    @classmethod
    def of(cls, value) -> "Settings":
        if isinstance(value, cls):
            return value
        if value is None:
            return cls()
        if not isinstance(value, dict):
            value = {f.name: getattr(value, f.name) for f in fields(cls) if hasattr(value, f.name)}
        known = {f.name for f in fields(cls)}
        return replace(cls(), **{k: int(v) for k, v in value.items() if k in known and v is not None})


# What a loop above a query most likely means for the query, most relevant first: a per-item loop, a chunk loop,
# a walk through time windows, a fixed count; a retry or polling loop and a loop of unknown kind say least and
# come last. Within a class the nearest loop first, and at the same distance the one whose collection is another
# query's result (the N+1 shape). The nearest per-item loop comes before a query-driven one further up because
# it is the one that multiplies the query directly: putting every query-driven loop first can rank a loop several
# guessed calls away in front of the real one, one call up.
def relevance(loop: dict) -> int:
    return {"per-item": 0, "chunk": 1, "time-window": 2, "fixed": 3}.get(loop.get("kind"), 4)


def by_relevance(loop: dict) -> tuple:
    return relevance(loop), loop.get("hop", 0), 0 if loop.get("source") == "query" else 1


def loop_summary(first: dict, kinds: Counter, total: int, driven: int = 0) -> dict:
    """The most relevant loop of a site in a few fields, and how many loops of each kind are above it (all of
    them, listed or not). `query_per_item` is true only for a per-item loop: a retry or polling wrapper never is."""
    out = {"kind": first.get("kind", "unknown"), "hop": first.get("hop", 0), "file": first.get("file", ""), "line": first.get("line", 0),
           "driver": first.get("driver"), "uses_loop_var": first.get("uses_loop_var"), "verified": first.get("verified", True),
           "query_per_item": first.get("kind") == "per-item", "loops": total,
           "driven_by_query": driven,       # loops above the site, of any kind, whose collection is a query's result
           "by_kind": {k: n for k, n in sorted(kinds.items(), key=lambda kv: (relevance({"kind": kv[0]}), kv[0]))}}
    return out


# --------------------------------------------------------------------------- per-language syntax

_ITER_TS = {"map", "forEach", "flatMap", "filter", "reduce", "some", "every", "each", "eachSeries", "mapSeries",
            "eachLimit", "mapLimit", "pMap", "pmap", "forEachAsync", "mapAsync", "find", "findIndex", "reduceRight"}
SPECS: dict[str, dict] = {
    "go": {
        "loops": ("for_statement",),
        "closures": ("func_literal",),
        "funcs": ("function_declaration", "method_declaration", "func_literal"),
        "calls": ("call_expression",),
        "assigns": {"short_var_declaration": ("left", "right"), "assignment_statement": ("left", "right"),
                    "var_spec": ("name", "value"), "range_clause": ("left", "right")},
        "iter_always": {"ForEach", "ForEachWhile"}, "iter_guarded": {"Map", "FilterMap", "FlatMap", "Filter"},
        "guard": re.compile(r"^(lo|slices|iter|xslices)$"),
        "refs": ("identifier", "selector_expression"),
    },
    "python": {
        "loops": ("for_statement", "while_statement", "list_comprehension", "set_comprehension",
                  "dictionary_comprehension", "generator_expression"),
        "closures": ("lambda",),
        "funcs": ("function_definition", "lambda"),
        "calls": ("call",),
        "assigns": {"assignment": ("left", "right"), "augmented_assignment": ("left", "right"),
                    "for_statement": ("left", "right"), "for_in_clause": ("left", "right"),
                    "named_expression": ("name", "value")},
        "iter_always": {"imap", "imap_unordered", "starmap"}, "iter_guarded": {"map"},
        "guard": re.compile(r"^$|pool|executor|Pool|Executor"),
        "refs": ("identifier", "attribute"),
    },
    "rust": {
        "loops": ("for_expression", "while_expression", "loop_expression"),
        "closures": ("closure_expression",),
        "funcs": ("function_item", "closure_expression"),
        "calls": ("call_expression",),
        "assigns": {"let_declaration": ("pattern", "value"), "assignment_expression": ("left", "right"),
                    "compound_assignment_expr": ("left", "right"), "for_expression": ("pattern", "value"),
                    "let_condition": ("pattern", "value")},
        "iter_always": {"for_each", "try_for_each", "for_each_concurrent", "try_for_each_concurrent"},
        "iter_guarded": {"map", "filter_map", "flat_map", "then", "filter", "any", "all", "fold", "find_map", "inspect",
                         "and_then", "try_fold"},
        "guard": re.compile(r"\.(?:iter|into_iter|iter_mut|par_iter|into_par_iter|chunks|drain|keys|values|into_values|"
                            r"enumerate|windows|zip|lines|chars|bytes|rev|skip|take)\(|stream::iter|\bstream\b"),
        "refs": ("identifier", "scoped_identifier", "field_expression"),
    },
    "java": {
        "loops": ("for_statement", "enhanced_for_statement", "while_statement", "do_statement"),
        "closures": ("lambda_expression",),
        "funcs": ("method_declaration", "constructor_declaration", "lambda_expression"),
        "calls": ("method_invocation", "object_creation_expression"),
        "assigns": {"variable_declarator": ("name", "value"), "assignment_expression": ("left", "right"),
                    "enhanced_for_statement": ("name", "value")},
        "iter_always": {"forEach", "forEachOrdered", "forEachRemaining"},
        "iter_guarded": {"map", "flatMap", "filter", "mapToObj", "peek", "anyMatch", "allMatch", "noneMatch", "mapToInt",
                         "mapToLong", "reduce", "collect"},
        "guard": re.compile(r"[sS]tream\b|\.entrySet\(|\.values\(|\.keySet\("),
        "refs": ("identifier", "method_reference", "field_access"),
    },
    "typescript": {
        "loops": ("for_statement", "for_in_statement", "while_statement", "do_statement"),
        "closures": ("arrow_function", "function_expression", "function", "generator_function"),
        "funcs": ("function_declaration", "generator_function_declaration", "method_definition", "arrow_function",
                  "function_expression", "function", "generator_function"),
        "calls": ("call_expression", "new_expression"),
        "assigns": {"variable_declarator": ("name", "value"), "assignment_expression": ("left", "right"),
                    "augmented_assignment_expression": ("left", "right"), "for_in_statement": ("left", "right")},
        "iter_always": _ITER_TS, "iter_guarded": set(), "guard": re.compile(r"$^"),
        "refs": ("identifier", "member_expression"),
    },
}
# the call of a method by name, with the name captured as @m: only iterator methods are asked for
_ITER_PATTERNS = {
    "go": ["(call_expression function: (selector_expression field: (field_identifier) @m))"],
    "python": ["(call function: (attribute attribute: (identifier) @m))", "(call function: (identifier) @m)"],
    "rust": ["(call_expression function: (field_expression field: (field_identifier) @m))",
             "(call_expression function: (generic_function function: (field_expression field: (field_identifier) @m)))"],
    "java": ["(method_invocation name: (identifier) @m)"],
    "typescript": ["(call_expression function: (member_expression property: (property_identifier) @m))"],
}

_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_KEYWORDS = {"const", "let", "var", "mut", "ref", "final", "await", "async", "range", "in", "of", "for", "if", "else",
             "return", "new", "true", "false", "nil", "null", "None", "True", "False", "undefined", "self", "this", "_",
             "int", "string", "bool", "float", "i32", "i64", "u32", "u64", "usize", "str", "String", "Some", "Ok", "Err"}
_CTOR_NAMES = {"__init__", "constructor", "<init>", "__new__"}
_GROWS = "\x00grows "      # marks an assignment that is a mutator call's arguments (`xs.push(x)`), not a value
_MUTATORS = {"push", "append", "add", "put", "set", "insert", "extend", "update", "where", "and", "or", "bind", "push_bind",
             "arg", "args", "param", "setParameter", "addValue", "setdefault", "addAll", "putAll", "Where", "And", "Or",
             "Set", "Add", "Append", "push_str", "write", "andWhere", "orWhere", "values", "setString", "setLong",
             "setInt", "setObject", "addBatch", "filter"}

TIME_WORDS = {"window", "windows", "bucket", "buckets", "interval", "intervals", "period", "periods", "day", "days",
              "date", "dates", "hour", "hours", "week", "weeks", "month", "months", "year", "years", "minute", "minutes",
              "timerange", "daterange", "since", "until", "timeslot", "timeslots"}
CHUNK_WORDS = {"chunk", "chunks", "chunked", "batch", "batches", "batched", "page", "pages", "partition", "partitions",
               "paginate", "paginated", "pagination"}
TIME_PLURALS = {w for w in TIME_WORDS if w.endswith("s")} | {"timerange", "daterange"}
CHUNK_PLURALS = {"chunks", "batches", "pages", "partitions"}
# names of a loop that pages through a result, matched inside identifiers with `_` removed and lower-cased
_PAGING = re.compile(r"cursor|offset|hasmore|nexttoken|nextpage|pagetoken|continuation|lastid|startafter|lastkey|"
                     r"lastseen|\bpage\b|pageno|pagenum|\bmarker\b|\bafter(?:id|key|tenant|ts|time|seq)\w*")
# `if len(page) < pageSize { break }`, `if (rows.length === 0) break`, `if not rows: break`
_SHORT_PAGE = re.compile(r"if\s*\(?\s*(?:len\(\s*\w+\s*\)\s*(?:<|==)\s*[\w.]+|\w+\.(?:length|size\(\)|len\(\))\s*(?:<|===?)\s*[\w.]+|"
                         r"not\s+\w+|!\s*\w+(?:\.length)?|\w+\.(?:isEmpty|is_empty)\(\))\s*\)?\s*[:{]?\s*(?:\n\s*)?(?:break|return)\b")
_DRAIN = re.compile(r"^\(?\s*(?:len\(\s*[\w.]+\s*\)\s*(?:>|!=)\s*0|[\w.]+\.(?:length|size\(\))\s*(?:>|!==?)\s*0|"
                    r"!\s*[\w.]+\.(?:isEmpty|is_empty|empty)\(\)|\w*(?:queue|stack|pending|todo|worklist|remaining|frontier)\w*|"
                    r"not\s+[\w.]+\.empty\(\))\s*\)?$", re.I)
RETRY_WORDS = {"retry", "retries", "attempt", "attempts", "tries", "backoff", "poll", "polling", "tick", "ticker",
               "heartbeat", "retrying"}
_SLEEP = re.compile(r"\b(?:[sS]leep|sleep_ms|sleep_until|setTimeout|delay|Tick|NewTicker|ticker|interval\.tick|"
                    r"wait_for|time\.After|backoff|Backoff|wait_timeout)\b|\bselect\s*\{")
# A counted loop whose body leaves on success or goes round again on failure is a retry wrapper, whatever it is called.
_RETRY_BODY = re.compile(
    r"except\b[^\n]*:\s*\n(?:[^\n]*\n){0,4}?\s*continue\b|catch\s*(?:\([^)]*\))?\s*\{[^{}]*\bcontinue\b|"
    r"if\s+err\s*==\s*nil\s*\{\s*(?:return|break)\b|if\s+err\s*!=\s*nil\s*\{[^{}]*\bcontinue\b|"
    r"Err\([^)]*\)\s*=>\s*\{?[^{}]*\bcontinue\b|\.is_ok\(\)\s*\{\s*(?:return|break)\b")
# What an ORM translator writes on a site in a method that a framework calls once per row of a list.
_PER_ROW_NOTE = re.compile(r"once per row the serializer or resolver handles|of the row a serializer or resolver handles")
_CURSOR = re.compile(r"\.((?:try_|has_?|get_?)?(?:[nN]ext|recv|pop|poll|fetchone|read|[sS]can|shift|dequeue|take)\w*)\(")
_TIME_OPS = re.compile(r"\.(Before|After|Add|AddDate|plusDays|plusHours|plusMonths|plusMinutes|plusWeeks|isBefore|"
                       r"isAfter|add_days)\(|timedelta|Duration|chrono::|addDays|addHours|addMonths|setDate\(|"
                       r"relativedelta|date_range|dayjs|moment\(")
_CHUNK_CALL = re.compile(r"\b(chunks?|Chunk|chunked|batched|batch|partition|each_slice|chunks_exact|array_chunk|"
                         r"splitEvery|inBatches|in_batches|iter_chunks|chunkify|paginate|iter_pages)\w*\s*\(")
_WRAPPERS = re.compile(
    r"^(?:range\s+|await\s+|&mut\s+|&|\*)+|"
    r"\.(?:items|iteritems|values|keys|iter|into_iter|iter_mut|entrySet|keySet|stream|parallelStream|entries|all|"
    r"into_values|into_keys|par_iter|clone|cloned|copied|enumerate|rev|toList|collect|to_vec|as_slice|unwrap)\(\)$")
_WRAP_CALL = re.compile(r"^(?:enumerate|list|sorted|reversed|tuple|set|iter|tqdm|Object\.entries|Object\.keys|"
                        r"Object\.values|Array\.from|std::iter::IntoIterator::into_iter)\((.*)\)$", re.S)
_LITERAL = re.compile(
    r"^(?:&?(?:\[[\d.\s]*\]|map\[[^\]]+\])[\w.*\[\]]*\s*\{|&?\[|\(|\{|vec!\s*\[|"
    r"(?:List|Set|Arrays|ImmutableList|ImmutableSet|EnumSet|Lists|Sets|Stream|Map)\.(?:of|asList|newArrayList|newHashSet)\s*\(|"
    r"new\s+[\w.<>]+\s*\[\s*\]\s*\{|frozenset\(\s*[\[({]|tuple\(\s*[\[(])")
_EMPTY = re.compile(r"(?:\[\]|\{\}|nil|null|None|Vec::new\(\)|vec!\[\]|list\(\)|dict\(\)|set\(\)|make\(.*\)|"
                    r"new\s+[\w.]+(?:<[^>]*>)?\(\d*\)|\[\][\w.*\[\]]+\{\}|Vec::with_capacity\(.*\)|\[\]\s+as\s+.+)$")


# `if batch.Done { break }`, `if not page.has_more: break`: a loop that leaves when the last page was read
_PAGE_DONE = re.compile(r"\bif\s*\(?\s*(?:!\s*|not\s+)?[\w.]*(?:\b|\.|_)(?:[dD]one|DONE|[hH]as_?[mM]ore|HAS_MORE|[iI]s_?[lL]ast|[eE]xhausted|"
                        r"[fF]inished|[cC]omplete)\b\s*\)?\s*[:{]?\s*(?:\n\s*)?break\b")
_ASSIGNED = re.compile(r"(?m)^\s*([\w.]+)\s*(?::=|\+=|=(?!=))")      # `result.Cursor = batch.NextCursor`: what a pass assigns
_STRUCT_TYPE = re.compile(r"^&?\[[\d.\s]*\]\*?struct\s*\{")


def _anonymous_struct(text: str) -> str:
    """A Go literal of an anonymous struct type (`[]struct{ a, b string }{{..}, {..}}`) with the type's field list cut
    out (`[]T{{..}, {..}}`), so its elements can be counted; any other text as it is."""
    m = _STRUCT_TYPE.match(text)
    if m is None:
        return text
    depth = 0
    for i in range(m.end() - 1, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return "[]T" + text[i + 1:].lstrip()
    return text


def _debug() -> bool:
    from . import origins
    return origins.DEBUG


def _words(text: str) -> set[str]:
    out = set()
    for ident in _IDENT.findall(text):
        for part in re.split(r"_+|(?<=[a-z0-9])(?=[A-Z])|\$", ident):
            if part:
                out.add(part.lower())
    return out


def _names(text: str) -> list[str]:
    return [n for n in _IDENT.findall(text) if n not in _KEYWORDS and not n[0].isupper()] or \
           [n for n in _IDENT.findall(text) if n not in _KEYWORDS]


def _t(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _mentions(text: str, names) -> bool:
    if not names or not text:
        return False
    for n in names:
        if n in text and re.search(r"(?<![\w.$])" + re.escape(n) + r"(?![\w$])", text):
            return True
    return False


def _top_level_items(text: str) -> int | None:
    """Elements of a bracketed literal: the commas at depth 1, plus one. None when the text is not one closed
    literal or holds a spread (`...xs`, `*xs`)."""
    m = _LITERAL.match(text)
    if m is None:
        return None
    depth, items, quote, seen_any, i, n = 0, 0, "", False, m.end() - 1, len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'`":
            quote, seen_any = c, True
        elif c in "[({":
            depth += 1
            if depth > 1:
                seen_any = True
        elif c in "])}":
            depth -= 1
            if depth == 0:
                if text[i + 1:].strip().rstrip(")").strip():
                    return None
                return items + 1 if seen_any else 0
        elif c == "," and depth == 1:
            if text[i + 1:].strip()[:1] not in ("]", ")", "}"):      # not a trailing comma
                items += 1
        elif not c.isspace():
            if depth == 1 and (text.startswith("...", i) or (c == "*" and text[i - 1] in "[(, \n")):
                return None
            seen_any = True
        i += 1
    return None


class _Loop:
    """One loop of one file as the scan sees it: its extent, and the part of it that runs once (`ex`)."""

    __slots__ = ("sb", "eb", "ex_sb", "ex_eb", "line", "callback", "later")

    def __init__(self, sb, eb, ex_sb, ex_eb, line, callback=False):
        self.sb, self.eb, self.ex_sb, self.ex_eb, self.line, self.callback = sb, eb, ex_sb, ex_eb, line, callback
        self.later: tuple = ()      # handlers defined in the body (onClick={() => ...}): they run on an event, not per item

    def holds(self, pos: int) -> bool:
        return self.sb <= pos < self.eb and not (self.ex_sb <= pos < self.ex_eb) and not any(a <= pos < b for a, b in self.later)


# A function written as an event handler (a JSX `on*` attribute or an `on*:` property): defined in a loop's body, it
# runs when the event fires, not once per item of the loop.
_HANDLER_QUERIES = ("(jsx_attribute (property_identifier) @n (jsx_expression [(arrow_function) (function_expression)] @h))",
                    "(pair key: (property_identifier) @n value: [(arrow_function) (function_expression)] @h)")
_HANDLER_NAME = re.compile(r"on[A-Z]\w*")
_handler_q: dict[int, list] = {}


def _handlers(language, root) -> list[tuple[int, int]]:
    qs = _handler_q.get(id(language))
    if qs is None:
        qs = []
        for text in _HANDLER_QUERIES:
            try:
                qs.append(Query(language, text))
            except Exception:       # noqa: BLE001 -- a grammar without JSX
                pass
        _handler_q[id(language)] = qs
    out = []
    for q in qs:
        for _, caps in QueryCursor(q).matches(root):
            n, h = caps.get("n") or [], caps.get("h") or []
            if n and h and _HANDLER_NAME.fullmatch(_t(n[0])):
                out.append((h[0].start_byte, h[0].end_byte))
    return out


def _once_part(lang: str, node: Node) -> Node | None:
    """The part of a loop statement evaluated once: the collection of a for-each, the initializer of a counted loop."""
    t = node.type
    if lang == "go":
        for c in node.named_children:
            if c.type == "range_clause":
                return c.child_by_field_name("right")
            if c.type == "for_clause":
                return c.child_by_field_name("initializer")
        return None
    if lang == "python":
        if t == "for_statement":
            return node.child_by_field_name("right")
        if t != "while_statement":
            first = next((c for c in node.named_children if c.type == "for_in_clause"), None)
            return first.child_by_field_name("right") if first is not None else None
        return None
    if lang == "rust":
        return node.child_by_field_name("value") if t == "for_expression" else None
    if lang == "java":
        if t == "enhanced_for_statement":
            return node.child_by_field_name("value")
        return node.child_by_field_name("init") if t == "for_statement" else None
    if t == "for_in_statement":
        return node.child_by_field_name("right")
    return node.child_by_field_name("initializer") if t == "for_statement" else None


def call_parts(lang: str, node: Node) -> tuple[str, str, list[Node]]:
    """(name called, receiver text, argument nodes) of a call node; name "" when it is not a plain call."""
    if lang == "java":
        if node.type == "object_creation_expression":
            typ = _t(node.child_by_field_name("type"))
            name, recv = re.sub(r"<.*", "", typ).split(".")[-1], ""
        else:
            name, recv = _t(node.child_by_field_name("name")), _t(node.child_by_field_name("object"))
        args = node.child_by_field_name("arguments")
        return name, recv, list(args.named_children) if args is not None else []
    if lang == "typescript" and node.type == "new_expression":
        ctor = _t(node.child_by_field_name("constructor"))
        args = node.child_by_field_name("arguments")
        return ctor.split(".")[-1], "", list(args.named_children) if args is not None else []
    fn = node.child_by_field_name("function")
    args = node.child_by_field_name("arguments")
    arg_nodes: list[Node] = []
    if args is not None:
        if args.type in ("generator_expression", "template_string"):
            arg_nodes = [args]
        else:
            for a in args.named_children:
                if a.type == "comment":
                    continue
                arg_nodes.append(a)
    name = recv = ""
    for _ in range(4):
        if fn is None:
            break
        t = fn.type
        if t in ("identifier", "field_identifier", "property_identifier"):
            name = _t(fn)
            break
        if t in ("selector_expression", "field_expression"):
            name = _t(fn.child_by_field_name("field"))
            recv = _t(fn.child_by_field_name("operand") or fn.child_by_field_name("value"))
            break
        if t == "attribute":
            name, recv = _t(fn.child_by_field_name("attribute")), _t(fn.child_by_field_name("object"))
            break
        if t == "member_expression":
            name, recv = _t(fn.child_by_field_name("property")), _t(fn.child_by_field_name("object"))
            break
        if t == "scoped_identifier":
            name, recv = _t(fn.child_by_field_name("name")), ""
            break
        if t in ("generic_function", "index_expression", "parenthesized_expression", "await_expression",
                 "non_null_expression", "instantiation_expression", "type_instantiation_expression"):
            fn = fn.child_by_field_name("function") or fn.child_by_field_name("operand") or \
                (fn.named_children[0] if fn.named_children else None)
            continue
        break
    return name, recv, arg_nodes


def _ref_name(node: Node) -> str:
    """The function a bare argument may name: `fetchOne`, `this.load`, `Repo::find`, `s.worker`."""
    t = node.type
    if t == "identifier":
        return _t(node)
    if t in ("selector_expression", "field_expression"):
        return _t(node.child_by_field_name("field"))
    if t == "attribute":
        return _t(node.child_by_field_name("attribute"))
    if t == "member_expression":
        return _t(node.child_by_field_name("property"))
    if t == "scoped_identifier":
        return _t(node.child_by_field_name("name"))
    if t == "method_reference":
        return _t(node.named_children[-1]) if node.named_children else ""
    return ""


def _is_bundle(src: bytes) -> bool:
    """A large file of very long lines (a bundle, minified code): not scanned."""
    return len(src) > 20_000 and len(src) / (src.count(b"\n") + 1) > 1000


def scan_tree(lang: str, language, tree, query) -> tuple:
    """What the scan reads from one file's syntax tree, as plain values, so the tree can be let go:
    (language name, loops, functions handed to iterator methods as (byte, name, line), the calls inside the
    loops in source order as (byte, name, ((argument byte, name of a function handed over), ...))).
    `query(language, lang, which)` gives the compiled queries."""
    spec = SPECS[lang]
    root = tree.root_node
    caps = QueryCursor(query(language, lang, "scan")).captures(root)
    loops: list[_Loop] = []
    for node in caps.get("loop", ()):
        once = _once_part(lang, node)
        loops.append(_Loop(node.start_byte, node.end_byte, once.start_byte if once is not None else -1,
                           once.end_byte if once is not None else -1, node.start_point[0] + 1))
    always, guard, closures, ref_types = spec["iter_always"], spec["guard"], spec["closures"], spec["refs"]
    refs: list[tuple[int, str, int]] = []
    for node in caps.get("iter", ()):
        name, recv, args = call_parts(lang, node)
        if name not in always and not (name in spec["iter_guarded"] and guard.search(recv)):
            continue
        for a in args:
            if a.type in closures:
                loops.append(_Loop(a.start_byte, a.end_byte, -1, -1, node.start_point[0] + 1, True))
            elif a.type in ref_types:
                refs.append((a.start_byte, _ref_name(a), node.start_point[0] + 1))
    if loops and lang == "typescript":
        for a, b in _handlers(language, root):
            for lp in loops:
                if lp.sb < a and b <= lp.eb:
                    lp.later += ((a, b),)
    # the calls inside loops: asked for one outermost loop at a time, so a file's other calls cost nothing
    calls: dict[int, Node] = {}
    if loops:
        calls_q = query(language, lang, "calls")
        end = -1
        for lp in sorted(loops, key=lambda lp: (lp.sb, -lp.eb)):
            if lp.sb < end or lp.eb - lp.sb < 2:
                continue
            end = lp.eb
            cur = QueryCursor(calls_q)
            cur.set_byte_range(lp.sb, lp.eb)
            for node in cur.captures(root).get("call", ()):
                calls[node.start_byte * 4 + (1 if node.type.startswith(("new", "object")) else 0)] = node
    out = []
    for node in sorted(calls.values(), key=lambda c: c.start_byte):
        name, _, args = call_parts(lang, node)
        # the same few names over and over: one string object for each
        out.append((node.start_byte, sys.intern(name), tuple((a.start_byte, sys.intern(_ref_name(a))) for a in args if a.type in ref_types)))
    return lang, loops, refs, out


class Prescan:
    """The scan's reading of each file, taken while the call graph has the file's tree (`origins.TREE_HOOK`),
    so that the tracker does not parse every file a second time. A file without a reading here is read and
    parsed by the tracker as before."""

    def __init__(self) -> None:
        self.files: dict[str, tuple] = {}
        self._queries: dict[tuple[int, str], Query] = {}
        self.errors = 0

    def add(self, lang: str, language, rel: str, src: bytes, tree) -> None:
        if lang not in SPECS or language is None or _is_bundle(src):
            return
        try:
            self.files[rel] = scan_tree(lang, language, tree, lambda *a: Tracker._query(self, *a))
        except Exception:
            if _debug():
                raise
            self.errors += 1      # the tracker reads the file itself, and counts the error if it fails again


# --------------------------------------------------------------------------- the tracker

class Tracker:
    """Built once per run, after the call graph. `origins.annotate` calls `walked`, `keep`, `attach`, `site`
    and `summary`; everything else is internal."""

    def __init__(self, root, ix, langs, callers, entries, sites, settings=None, prescan: "Prescan | None" = None):
        self.cfg = Settings.of(settings)
        self._pre: dict[str, tuple] = prescan.files if prescan is not None else {}
        self.root, self.ix, self.langs, self.callers, self.entries = root, ix, langs, callers, entries
        self.on = bool(self.cfg.loops)
        self.seconds = 0.0
        self.file_loops: dict[str, list[_Loop]] = {}
        self.calls: dict[tuple, list[tuple]] = defaultdict(list)     # (owner id, name) -> [(call byte, loop indexes)]
        self._edge: dict[tuple[int, int], tuple] = {}
        self._hits: dict[int, list] = {}
        self._parsed: OrderedDict[str, tuple] = OrderedDict()
        self._parsers: dict[int, Parser] = {}
        self._queries: dict[tuple[int, str], Query] = {}
        self._fn_node: dict[int, object] = {}
        self._assigns: dict[int, list] = {}
        self._params: dict[int, tuple] = {}
        self._fn_calls: dict[int, list] = {}
        self._loop_info: dict[tuple[str, int], dict] = {}
        self._callees: dict[int, list[int]] | None = None
        self._below: dict[int, tuple] = {}
        self._ref_hop: dict[tuple[int, int], bool] = {}
        self._line_starts: dict[str, list[int]] = {}
        self.fn_sites: dict[int, list[dict]] = defaultdict(list)
        self._sites, self._by_line = sites, None
        self.scan_errors = 0
        if not self.on:
            return
        started = time.monotonic()
        for s in sites:
            if s.get("kind") == "sql_file":
                continue
            fn = ix.at_line(s["file"], s["line"])
            if fn is not None:
                self.fn_sites[fn.id].append(s)
        names = {f.name for f in ix.fns}
        names.update(re.split(r"\.|::", f.container)[-1] for f in ix.fns if f.container)
        self._known = names
        for rel in list(ix.by_file):
            try:
                self._scan(rel)
            except Exception:
                if _debug():
                    raise
                self.scan_errors += 1
        self.seconds += time.monotonic() - started

    # ---- languages --------------------------------------------------------------------
    def _language(self, lang: str, rel: str):
        if lang == "typescript":
            from .typescript import language_for
            return language_for(rel)
        return getattr(self.langs.get(lang), "language", None)

    def _parser(self, language) -> Parser:
        p = self._parsers.get(id(language))
        if p is None:
            p = self._parsers[id(language)] = Parser(language)
        return p

    def _query(self, language, lang: str, which: str) -> Query:
        q = self._queries.get((id(language), which))
        if q is None:
            spec = SPECS[lang]
            if which == "scan":         # loops, and the calls of iterator methods (the rest of the calls are not read)
                names = " ".join(f'"{n}"' for n in sorted(spec["iter_always"] | spec["iter_guarded"]))
                parts = [f"({t}) @loop" for t in spec["loops"]]
                parts += [f"({p} (#any-of? @m {names})) @iter" for p in _ITER_PATTERNS[lang]]
            else:
                parts = [f"({t}) @call" for t in spec["calls"]]
                if which == "detail":
                    parts += [f"({t}) @assign" for t in spec["assigns"]]
            q = self._queries[(id(language), which)] = Query(language, " ".join(parts))
        return q

    def _read(self, rel: str) -> bytes | None:
        from .origins import _read_source
        return _read_source(self.root, rel)

    # ---- scan -------------------------------------------------------------------------
    def _scan(self, rel: str) -> None:
        fns = self.ix.by_file.get(rel)
        if not fns:
            return
        lang = fns[0].lang
        spec = SPECS.get(lang)
        language = self._language(lang, rel) if spec else None
        if language is None:
            return
        pre = self._pre.pop(rel, None) if self._pre else None
        if pre is None or pre[0] != lang:
            src = self._read(rel)
            if src is None or _is_bundle(src):
                return
            pre = scan_tree(lang, language, self._parser(language).parse(src), self._query)
        _, found, refs, calls = pre
        loops: list[_Loop] = list(found)
        ref_types = spec["refs"]
        # (byte, name, line) of a function handed to an iterator method
        ref_hits: list[tuple[int, str, int]] = [r for r in refs if r[1] in self._known]
        if not loops and not ref_hits:
            self.file_loops[rel] = []
            return
        for pos, ref, line in ref_hits:      # `xs.map(fetchOne)`: a loop with no body of its own in this file
            loops.append(_Loop(pos, pos + 1, -1, -1, line, True))
        loops.sort(key=lambda lp: (lp.sb, -lp.eb))
        self.file_loops[rel] = loops
        at_byte, known = self.ix.at_byte, self._known
        for pos, ref, _ in ref_hits:
            owner = at_byte(rel, pos)
            if owner is not None:
                inside = self._holding(loops, pos)
                self.calls[(owner.id, ref)].append((pos, tuple(inside)))
        stack: list[int] = []
        li, n = 0, len(loops)
        for pos, name, arg_refs in calls:
            while li < n and loops[li].sb <= pos:
                stack.append(li)
                li += 1
            while stack and loops[stack[-1]].eb <= pos:
                stack.pop()
            if not stack:
                continue
            stack[:] = [i for i in stack if loops[i].eb > pos]
            inside = [i for i in reversed(stack) if loops[i].holds(pos)]
            if not inside:
                continue
            owner = None
            if name in known:
                owner = at_byte(rel, pos)
                if owner is not None:
                    self.calls[(owner.id, name)].append((pos, tuple(inside)))
            for a_pos, ref in arg_refs:
                if ref in known and ref != name:
                    owner = owner or at_byte(rel, pos)
                    if owner is not None:
                        self.calls[(owner.id, ref)].append((a_pos, tuple(inside)))

    @staticmethod
    def _holding(loops: list[_Loop], pos: int) -> list[int]:
        """Indexes of the loops that hold a byte, innermost first."""
        out = []
        for i, lp in enumerate(loops):
            if lp.sb > pos:
                break
            if lp.holds(pos):
                out.append(i)
        out.reverse()
        return out

    # ---- edges ------------------------------------------------------------------------
    def _own(self, fn, rel: str, idxs) -> tuple:
        """Of some loops of a file, those that belong to a function's own body (a loop that is the whole
        function is the callback loop around an inline function, and belongs to its parent)."""
        loops = self.file_loops.get(rel) or ()
        return tuple(i for i in idxs if loops[i].sb >= fn.sb and loops[i].eb <= fn.eb
                     and not (loops[i].sb == fn.sb and loops[i].eb == fn.eb))

    def _call_names(self, f) -> list[str]:
        names = [f.name]
        if f.container:
            simple = re.split(r"\.|::", f.container)[-1]
            if f.name in _CTOR_NAMES or f.name == simple or (f.lang == "rust" and f.name == "new"):
                names.append(simple)
        return names

    def chains(self, caller: int, callee: int) -> tuple:
        """The loops of `caller` that its calls to `callee` sit in: one chain per distinct place, each
        ((file, loop index), ...) innermost first. Empty when no call to it is in a loop."""
        key = (caller, callee)
        got = self._edge.get(key)
        if got is not None:
            return got
        fns = self.ix.fns
        c, f = fns[caller], fns[callee]
        found: dict[tuple, None] = {}
        for name in self._call_names(f):
            for _, idxs in self.calls.get((caller, name), ()):
                own = self._own(c, c.file, idxs)
                if own:
                    found[own] = None
        if f.lex is c and f.file == c.file and (f.inline or not found):
            loops = self.file_loops.get(c.file)
            if loops:
                # the closure itself may be the callback of an iterator method: that loop starts where it does
                own = self._own(c, c.file, self._holding(loops, f.sb))
                if own:
                    found[own] = None
        got = self._edge[key] = tuple(tuple((c.file, i) for i in chain) for chain in found)
        return got

    def edge(self, caller: int, callee: int) -> tuple:
        """Every loop of `caller` around a call to `callee`, each once, inner before outer."""
        chains = self.chains(caller, callee)
        if len(chains) == 1:
            return chains[0]
        return tuple(dict.fromkeys(ref for chain in chains for ref in chain))

    # ---- the walk ---------------------------------------------------------------------
    def walked(self, fid: int, seen: dict, parent: dict) -> None:
        """Called by `origins.reach` with its finished walk from one function: every caller edge it looked at
        that sits in a loop becomes a hit (hops, path of function ids from the site up, loops, guessed)."""
        if not self.on or fid in self._hits:
            return
        started = time.monotonic()
        callers, guessed, depth_max = self.callers, self.ix.guessed, self.cfg.loop_depth
        hits: dict[tuple, tuple] = {}
        edge, fns = self.edge, self.ix.fns
        start_test = fns[fid].test
        for state, depth in seen.items():
            if depth >= depth_max:
                continue
            f, g = state
            for c in callers.get(f, ()):
                loops = edge(c, f)
                if not loops or (fns[c].test and not start_test):
                    continue        # a loop in a test says nothing about how the application runs the query
                unsure = bool(g or guessed.get((f, c), 0))
                for ref in loops:
                    old = hits.get(ref)
                    if old is None or (old[2], old[0]) > (unsure, depth + 1):
                        hits[ref] = (depth + 1, state, unsure, c)
        out = []
        for ref, (hop, state, unsure, c) in hits.items():
            path, cur = [], state
            while cur in parent:
                path.append(cur[0])
                cur = parent[cur][0]
            path.append(cur[0])
            path.reverse()
            path.append(c)
            out.append((hop, unsure, ref, tuple(path)))
        out.sort(key=lambda h: (h[0], h[1], h[2]))
        self._hits[fid] = out
        self.seconds += time.monotonic() - started

    def keep(self, found: dict, states: dict) -> set:
        """Entry points whose path `reach` should record: the ones `annotate` can list for a site."""
        if not self.on or not found:
            return set()
        from .origins import KIND_ORDER, TEST_KINDS
        ranked = []
        for e, hops in found.items():
            ent = self.entries[e]
            ranked.append((ent.kind in TEST_KINDS, bool(states[e][1]), hops, KIND_ORDER.get(ent.kind, 9), ent.name, ent.kind,
                           ent.file, ent.line, e))
        ranked.sort()
        k = self.cfg.max_origins
        return {r[8] for r in ranked[:k]} | {r[8] for r in [r for r in ranked if not r[0]][:k]}

    # ---- detail: parsed files ---------------------------------------------------------
    def _tree(self, rel: str):
        got = self._parsed.get(rel)
        if got is not None:
            self._parsed.move_to_end(rel)
            return got
        fns = self.ix.by_file.get(rel)
        lang = fns[0].lang if fns else ""
        language = self._language(lang, rel) if lang in SPECS else None
        src = self._read(rel) if language is not None else None
        got = (None, None, lang, None) if src is None else (src, self._parser(language).parse(src), lang, language)
        self._parsed[rel] = got
        while len(self._parsed) > max(2, self.cfg.loop_parse_cache):
            old, _ = self._parsed.popitem(last=False)
            for fid in [f.id for f in self.ix.by_file.get(old, ())]:
                self._fn_node.pop(fid, None)
        return got

    def _node_at(self, rel: str, sb: int, types) -> Node | None:
        src, tree, _, _ = self._tree(rel)
        if tree is None:
            return None
        n = tree.root_node.descendant_for_byte_range(sb, sb)
        while n is not None and n.start_byte >= sb:
            if n.start_byte == sb and n.type in types:
                return n
            n = n.parent
        return None

    def _line_byte(self, rel: str, line: int) -> int:
        starts = self._line_starts.get(rel)
        if starts is None:
            src = self._tree(rel)[0] or b""
            starts = [0] + [m.end() for m in re.finditer(b"\n", src)]
            if len(self._line_starts) > 4 * max(2, self.cfg.loop_parse_cache):
                self._line_starts.clear()
            self._line_starts[rel] = starts
        return starts[min(max(line - 1, 0), len(starts) - 1)]

    def _fn_def(self, fn) -> Node | None:
        """The definition node of a function of the index (None for a module)."""
        if fn.module:
            return None
        src, tree, lang, _ = self._tree(fn.file)
        if tree is None:
            return None
        funcs = SPECS[lang]["funcs"]
        n = tree.root_node.descendant_for_byte_range(fn.sb, max(fn.sb, fn.eb - 1))
        if n is None:
            return None
        if n.type in funcs:
            return n
        todo = deque([n])
        steps = 0
        while todo and steps < 200:
            cur = todo.popleft()
            steps += 1
            for c in cur.named_children:
                if c.end_byte <= fn.sb or c.start_byte >= fn.eb:
                    continue
                if c.type in funcs:
                    return c
                todo.append(c)
        return None

    def params(self, fn) -> tuple[list[list[str]], str]:
        """Parameter names by position (a destructured parameter has several), and the receiver's name."""
        got = self._params.get(fn.id)
        if got is not None:
            return got
        node = self._fn_def(fn)
        lang = fn.lang
        out: list[list[str]] = []
        recv = {"python": "self", "typescript": "this", "java": "this", "rust": "self"}.get(lang, "")
        if node is not None:
            if lang == "go":
                r = node.child_by_field_name("receiver")
                if r is not None:
                    names = _names(_t(r).split(" ")[0].strip("("))
                    recv = names[0] if names else ""
                plist = node.child_by_field_name("parameters")
                for p in (plist.named_children if plist is not None else ()):
                    ns = [_t(c) for c in p.children_by_field_name("name")]
                    out.extend([[n] for n in ns] or [[]])
            elif lang == "python":
                plist = node.child_by_field_name("parameters")
                for i, p in enumerate(plist.named_children if plist is not None else ()):
                    text = _t(p)
                    if p.type in ("keyword_separator", "positional_separator"):
                        continue
                    name = re.match(r"\*{0,2}\s*([A-Za-z_]\w*)", text)
                    name = name.group(1) if name else ""
                    if i == 0 and name in ("self", "cls") and fn.container:
                        recv = name
                        continue
                    out.append([name] if name else [])
            elif lang == "rust":
                plist = node.child_by_field_name("parameters")
                for p in (plist.named_children if plist is not None else ()):
                    if p.type == "self_parameter":
                        continue
                    pat = p.child_by_field_name("pattern") or p
                    out.append(_names(_t(pat).split(":")[0]))
            elif lang == "java":
                plist = node.child_by_field_name("parameters")
                if plist is not None and plist.type == "identifier":
                    out.append([_t(plist)])
                else:
                    for p in (plist.named_children if plist is not None else ()):
                        nm = p.child_by_field_name("name")
                        out.append([_t(nm)] if nm is not None else _names(_t(p))[-1:])
            else:
                single = node.child_by_field_name("parameter")
                plist = node.child_by_field_name("parameters")
                if single is not None:
                    out.append([_t(single)])
                for p in (plist.named_children if plist is not None else ()):
                    if p.type in ("comment", "decorator"):
                        continue
                    pat = p.child_by_field_name("pattern") or p.child_by_field_name("left") or p
                    text = _t(pat)
                    if p.type not in ("required_parameter", "optional_parameter"):
                        text = text.split("=")[0]
                    if text.strip() == "this":
                        continue
                    out.append(_names(text))
        got = self._params[fn.id] = (out, recv)
        return got

    def _detail(self, fn) -> tuple[list, list]:
        """(assignments, calls) of one function's own body. An assignment is (byte, names bound, source text);
        a call is (byte, name, receiver text, argument texts, keyword names)."""
        got = self._assigns.get(fn.id)
        if got is not None:
            return got, self._fn_calls[fn.id]
        src, tree, lang, language = self._tree(fn.file)
        assigns: list[tuple] = []
        calls: list[tuple] = []
        if tree is not None:
            spec = SPECS[lang]
            cur = QueryCursor(self._query(language, lang, "detail"))
            cur.set_byte_range(fn.sb, fn.eb)
            caps = cur.captures(tree.root_node)
            at_byte = self.ix.at_byte
            fields_of = spec["assigns"]
            for node in caps.get("assign", ()):
                if not (fn.sb <= node.start_byte < fn.eb):
                    continue
                lf, rf = fields_of[node.type]
                left, right = node.child_by_field_name(lf), node.child_by_field_name(rf)
                if left is None or right is None:
                    continue
                ltext = _t(left)
                if re.match(r"\s*(?:self|this)\b", ltext):
                    continue
                names = _names(ltext)
                if ("." in ltext or "[" in ltext) and not ltext.lstrip().startswith(("[", "(", "{")):
                    names = names[:1]       # `state.cursor = x`, `out[k] = x`: the object changes
                if names:
                    assigns.append((node.start_byte, names, _t(right)))
            closures = spec["closures"]
            for node in caps.get("call", ()):
                if not (fn.sb <= node.start_byte < fn.eb):
                    continue
                name, recv, args = call_parts(lang, node)
                texts, kws = [], []
                for a in args:
                    if a.type == "keyword_argument":
                        kws.append(_t(a.child_by_field_name("name")))
                        texts.append(_t(a.child_by_field_name("value")))
                    else:
                        kws.append("")
                        texts.append(_t(a))
                    if a.type in closures:      # a callback's parameters carry what the call was made on
                        ps = a.child_by_field_name("parameters") or a.child_by_field_name("parameter")
                        pnames = _names(_t(ps)) if ps is not None else []
                        if pnames:
                            assigns.append((a.start_byte, pnames, recv + " " + " ".join(_t(x) for x in args if x.type not in closures)))
                if name in _MUTATORS and recv and texts:
                    root = _IDENT.match(recv)
                    if root and root.group(0) not in ("self", "this"):
                        assigns.append((node.start_byte, [root.group(0)], _GROWS + " ".join(texts)))
                owner = at_byte(fn.file, node.start_byte)
                if name and (owner is fn or (owner is not None and owner.inline)):
                    calls.append((node.start_byte, name, recv, texts, kws))
        self._assigns[fn.id], self._fn_calls[fn.id] = assigns, calls
        if len(self._assigns) > 20000:
            for k in list(self._assigns)[:5000]:
                self._assigns.pop(k, None)
                self._fn_calls.pop(k, None)
        return assigns, calls

    def _closure(self, fn, seed: set[str]) -> set[str]:
        """Names of a function that may hold something derived from `seed` (flow-insensitive)."""
        tainted = set(seed)
        if not tainted:
            return tainted
        assigns, _ = self._detail(fn)
        for _ in range(6):
            grew = False
            for _, names, text in assigns:
                if not tainted.issuperset(names) and _mentions(text, tainted):
                    tainted.update(names)
                    grew = True
            if not grew:
                break
        return tainted

    # ---- detail: one loop -------------------------------------------------------------
    def loop_info(self, rel: str, idx: int) -> dict:
        key = (rel, idx)
        got = self._loop_info.get(key)
        if got is None:
            try:
                got = self._describe(rel, idx)
            except Exception:
                if _debug():
                    raise
                self.scan_errors += 1
                lp = self.file_loops[rel][idx]
                got = {"file": rel, "line": lp.line, "kind": "unknown", "kind_basis": "not read", "form": "unknown",
                       "_seed": set(), "_fn": None, "_range": (lp.sb, lp.eb)}
            self._loop_info[key] = got
        return got

    def _describe(self, rel: str, idx: int) -> dict:
        lp = self.file_loops[rel][idx]
        src, tree, lang, _ = self._tree(rel)
        spec = SPECS[lang]
        fn = self.ix.at_byte(rel, lp.sb)
        if fn is not None and fn.sb == lp.sb and fn.lex is not None:
            fn = fn.lex         # an inline handler that is itself the callback: the loop is its parent's
        cut = self.cfg.loop_text_chars
        info: dict = {"file": rel, "line": lp.line, "function": fn.symbol if fn is not None else ""}
        form, vars_, over, cond, update, init, body_text = "unknown", [], "", "", "", "", ""
        if lp.callback:
            form = "callback"
            node = self._node_at(rel, lp.sb, spec["closures"])
            if node is not None:
                ps = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
                vars_ = _names(re.sub(r":\s*[\w.<>\[\]|& ]+", "", _t(ps)))[:4] if ps is not None else []
                body_text = _t(node)
                call = node.parent
                while call is not None and call.type not in spec["calls"]:
                    call = call.parent
                if call is not None:
                    name, recv, args = call_parts(lang, call)
                    over = recv if recv and not spec["guard"].fullmatch(recv) else (_t(args[0]) if args and args[0] is not node else recv)
                    info["method"] = name
            else:       # a function handed over by name: `xs.map(fetchOne)`
                n = tree.root_node.descendant_for_byte_range(lp.sb, lp.sb) if tree is not None else None
                while n is not None and n.type not in spec["calls"]:
                    n = n.parent
                if n is not None:
                    name, recv, args = call_parts(lang, n)
                    over = recv or (_t(args[-1]) if len(args) > 1 else "")
                    info["method"] = name
        else:
            node = self._node_at(rel, lp.sb, spec["loops"])
            if node is None:
                raise LookupError(rel)
            t = node.type
            body = node.child_by_field_name("body")
            body_text = _t(body) if body is not None else _t(node)
            if lang == "go":
                form = "infinite"
                for c in node.named_children:
                    if c.type == "range_clause":
                        form, over = "for-each", _t(c.child_by_field_name("right"))
                        vars_ = _names(_t(c.child_by_field_name("left")))
                    elif c.type == "for_clause":
                        init, cond, update = (_t(c.child_by_field_name(k)) for k in ("initializer", "condition", "update"))
                        form = "counted" if (cond or init or update) else "infinite"
                        vars_ = _names(init.split(":=")[0].split("=")[0]) if init else []
                    elif body is None or c.id != body.id:
                        form, cond = "while", _t(c)
            elif lang == "python":
                if t == "while_statement":
                    cond = _t(node.child_by_field_name("condition"))
                    form = "infinite" if cond.strip("() ") in ("True", "1") else "while"
                else:
                    clause = node if t == "for_statement" else next((c for c in node.named_children if c.type == "for_in_clause"), None)
                    form = "for-each"
                    if clause is not None:
                        vars_, over = _names(_t(clause.child_by_field_name("left"))), _t(clause.child_by_field_name("right"))
                    if t != "for_statement":
                        body_text = _t(node)
            elif lang == "rust":
                if t == "for_expression":
                    form, over = "for-each", _t(node.child_by_field_name("value"))
                    vars_ = _names(_t(node.child_by_field_name("pattern")))
                elif t == "while_expression":
                    cond = _t(node.child_by_field_name("condition"))
                    form = "infinite" if cond.strip() == "true" else "while"
                    m = re.match(r"let\s+(.+?)\s*=\s*(.+)$", cond, re.S)
                    if m:
                        vars_ = _names(m.group(1))
                else:
                    form = "infinite"
            else:       # java, typescript
                if t in ("enhanced_for_statement", "for_in_statement"):
                    form = "for-each"
                    left = node.child_by_field_name("name" if lang == "java" else "left")
                    vars_ = _names(_t(left))
                    over = _t(node.child_by_field_name("value" if lang == "java" else "right"))
                elif t == "for_statement":
                    init = _t(node.child_by_field_name("init" if lang == "java" else "initializer"))
                    cond = _t(node.child_by_field_name("condition"))
                    update = _t(node.child_by_field_name("update" if lang == "java" else "increment"))
                    form = "counted" if cond.strip(" ;") else "infinite"
                    vars_ = _names(re.sub(r"^\s*(?:final\s+)?(?:let|var|const|[\w.<>\[\]]+)\s+(?=\w+\s*=)", "", init).split("=")[0]) if init.strip(" ;") else []
                else:
                    cond = _t(node.child_by_field_name("condition"))
                    form = "infinite" if cond.strip("() ") in ("true", "1") else "while"
        vars_ = [v for v in vars_ if v != "_"]
        # a counted loop over a collection is a for-each in older clothes: `i < len(xs)`, `i < xs.length`
        if form == "counted" and not over:
            m = re.search(r"<=?\s*(?:len\(\s*([\w.]+)\s*\)|([\w.]+?)\.(?:length|size\(\)|len\(\)|Count\b|count\(\)))", cond)
            if m is None:       # walked backwards: `i := len(xs) - 1; i >= 0; i--`
                m = re.search(r"=\s*(?:len\(\s*([\w.]+)\s*\)|([\w.]+?)\.(?:length|size\(\)|len\(\)))\s*-\s*1", init)
            if m:
                over = m.group(1) or m.group(2)
            else:
                m = re.search(r"<=?\s*([\w.]+)\s*$", cond.strip(" ;"))
                if m:
                    info["bound"] = m.group(1)
        if form == "for-each" and lang == "python":
            m = re.match(r"range\(\s*(?:0\s*,\s*)?len\(\s*([\w.]+)\s*\)\s*(?:,\s*(.+))?\)$", over.strip())
            if m:
                info["_range_step"] = bool(m.group(2))
        seed = set(vars_)
        if form in ("while", "infinite") or (form == "counted" and not vars_):
            # nothing names the item: what changes from one pass to the next is what the body assigns
            if fn is not None:
                assigns, _ = self._detail(fn)
                for pos, names, _ in assigns:
                    if lp.sb <= pos < lp.eb:
                        seed.update(names)
        info.update(form=form, _seed=seed, _fn=fn, _range=(lp.sb, lp.eb))
        if vars_:
            info["vars"] = vars_[:6]
        kind, basis = self._kind(lang, form, vars_, over, cond, update, init, body_text, info)
        source = self._source(fn, over, lp.sb, info, cond if form in ("while", "infinite") else "") if fn is not None else {}
        if source.get("count") is not None and "count" not in info:
            info["count"] = source["count"]
        if kind in ("per-item", "unknown") and source.get("source") == "literal":
            kind, basis = "fixed", "iterates a literal list"
        if kind == "per-item" and source.get("source") == "constant":
            kind, basis = "fixed", "iterates a constant"
        info["kind"], info["kind_basis"] = kind, basis
        if over.strip():
            info["over"] = " ".join(over.split())[:cut]
        elif cond.strip():
            info["condition"] = " ".join(cond.split())[:cut]
        for k in ("source", "driver", "from"):
            if source.get(k) is not None:
                info[k] = source[k]
        return info

    def _kind(self, lang, form, vars_, over, cond, update, init, body, info) -> tuple[str, str]:
        """A loop's kind and the rule that gave it. The rules read names and shapes, in this order: a retry or
        a wait, a chunk, a step through time, a fixed count, a walk over a collection."""
        last = re.findall(r"[A-Za-z_$][\w$]*", re.sub(r"\(.*", "", _WRAPPERS.sub("", over.strip())))[-1:]      # `batch.Days` -> Days
        item_words = _words(" ".join(vars_))                # what one pass is handed
        coll_words = _words(" ".join(last))                 # what the collection is called
        head_words = _words(" ".join((cond, update, init)))
        idents = " ".join(i.replace("_", "").lower() for i in _IDENT.findall(" ".join((cond, update, init))))
        if form in ("while", "infinite"):
            if _SLEEP.search(body) or _SLEEP.search(cond):
                seed = " ".join(i.replace("_", "").lower() for i in list(info.get("_seed") or ()) + _ASSIGNED.findall(body))
                if _PAGING.search(seed) and (_PAGE_DONE.search(body) or _SHORT_PAGE.search(body)):
                    # moves a cursor and leaves on the last page; the wait is a throttle between pages, not a poll
                    return "chunk", "pages through a result"
                return "retry-poll", "waits between passes"
            if head_words & RETRY_WORDS:
                return "retry-poll", "named as a retry"
            if lang == "go" and form == "infinite" and "select" in body and re.search(r"<-\s*[\w.]+", body):
                return "retry-poll", "waits on a channel"
            if _CURSOR.search(cond) or re.match(r"let\s+(?:Some|Ok)\s*\(", cond.strip()):
                return "per-item", "walks a cursor or iterator"
            if form == "while" and _DRAIN.search(cond.strip()):
                return "per-item", "drains a queue"
            if _TIME_OPS.search(cond):
                return "time-window", "steps through time"
            assigned = " ".join(i.replace("_", "").lower() for i in info.get("_seed") or ())
            leaves = re.search(r"\b(?:break|return)\b", body)
            if _PAGING.search(idents) or (_PAGING.search(assigned) and leaves):
                return "chunk", "pages through a result"
            if leaves and _SHORT_PAGE.search(body):
                return "chunk", "stops at a short or empty page"
            if head_words & TIME_WORDS:
                return "time-window", "steps through time"
            if form == "infinite":
                if re.search(r"\b(?:recv|Recv|accept|Accept|poll|Poll|next_message|ReadMessage|consume|Consume|receive|Receive|listen)\w*\(", body):
                    return "retry-poll", "waits for the next message"
                return "retry-poll", "runs until stopped"
            return "unknown", "a condition this does not read"
        if (item_words | head_words) & RETRY_WORDS:
            return "retry-poll", "named as a retry"
        if form == "for-each" and lang == "go" and re.search(r"(?:\.C|[cC]h(?:an)?(?:nel)?|time\.Tick\(.*\))$", over.strip()):
            return ("retry-poll", "ranges over a ticker") if re.search(r"\.C$|Tick", over.strip()) else ("per-item", "ranges over a channel")
        step = re.search(r"\+=\s*(?!1\b)[\w.]+|=\s*\w+\s*\+\s*(?!1\b)[\w.(]+", update) if form == "counted" else None
        sliced = bool(vars_) and re.search(
            r"\[\s*%s\s*(?::|\.\.)|\.(?:slice|subList|substring|sublist)\(\s*%s\b" % (re.escape(vars_[0]), re.escape(vars_[0])), body)
        time_named = bool((item_words | head_words) & TIME_WORDS) or bool(coll_words & TIME_PLURALS) or \
            bool(_TIME_OPS.search(cond + " " + update + " " + over))
        if item_words & CHUNK_WORDS or coll_words & CHUNK_PLURALS:
            return "chunk", "named as a chunk or page"
        if _CHUNK_CALL.search(over):
            return "chunk", "iterates chunks"
        if (step or info.pop("_range_step", False) or re.search(r"range\([^,()]+,[^,]+,[^,]+\)$|\.step_by\(", over.strip())) and not time_named:
            return "chunk", "steps by more than one"
        if sliced and not time_named:
            return "chunk", "the body takes a slice"
        if time_named:
            return "time-window", "steps through time" if form == "counted" else "named as a time range"
        count = None
        if form == "counted":
            m = re.search(r"<(=?)\s*(\d+)\s*;?\s*$", cond.strip())
            if m:
                count = int(m.group(2)) + (1 if m.group(1) else 0)
        else:
            m = re.match(r"(?:range\(\s*(\d+)\s*\)|(?:0\s*)?\.\.(=?)\s*(\d+)|(\d+))$", over.strip())
            if m:
                count = int(m.group(1) or m.group(3) or m.group(4)) + (1 if m.group(2) else 0)
        if count is not None:
            if _RETRY_BODY.search(body):          # `for i in range(3): try ... except: continue`: a pass is repeated only when it fails
                return "retry-poll", "tries again when a pass fails"
            info["count"] = count
            return "fixed", "a literal count"
        if form == "counted" and not over and not info.get("bound"):
            return "unknown", "a counted loop with no collection"
        if form == "for-each" and re.match(r"\(?\s*[\w.]*\s*\.\.|range\(\s*[\w.]+\s*(?:,\s*[\w.]+\s*)?\)$", over.strip()) \
                and not re.search(r"len\(|\.len\(\)|\.length|\.size\(\)", over):
            return "unknown", "counts to a number that is not in the source"
        return "per-item", "iterates a collection" if form != "callback" else "callback of an iterator method"

    # ---- detail: where the collection comes from ---------------------------------------
    def _source(self, fn, over: str, before: int, info: dict, cond: str = "", depth: int = 0) -> dict:
        raw = over
        text = " ".join(over.split())
        if not text and cond:
            m = re.search(r"([A-Za-z_][\w.]*)" + _CURSOR.pattern, cond) or \
                (re.search(r"([A-Za-z_][\w.]*?)(?:\.(?:length|size|isEmpty|is_empty|empty)\b|\s*\)|\s*$)", cond.replace("len(", "").lstrip("(! "))
                 if _DRAIN.search(cond.strip()) else None)
            text = m.group(1) if m else ""
        if not text and info.get("bound"):
            text = info["bound"]
        if not text:
            return {}
        for _ in range(4):
            new = _WRAPPERS.sub("", text).strip()
            m = _WRAP_CALL.match(new)
            if m:
                new = m.group(1).strip()
            if new == text:
                break
            text = new
        comp = re.match(r"[\[{(].*\bfor\b.+?\bin\b\s+(.+?)(?:\s+if\b.*)?[\]})]$", text) if fn.lang == "python" else None
        if comp:        # `{r[0] for r in rows}`: the collection is what the comprehension walks
            got = self._source(fn, comp.group(1), before, {}, "", depth + 1) if depth < 3 else {}
            return got or {"source": "local"}
        # Rust `let ids = { let mut stmt = conn.prepare(..)?; .. collect()? };`: a block that computes the value, not a list
        rust_block = fn.lang == "rust" and text.startswith("{") and ";" in text
        text = _anonymous_struct(text)      # Go `[]struct{ id string }{{"a"}, {"b"}}`: a literal list of two
        if _LITERAL.match(text) and not re.match(r"\(\s*await\b", text) and not rust_block:
            n = _top_level_items(text)
            if n == 0:
                return {"source": "local"}      # an empty list or map is filled later: not a list written in the source
            if n is not None and not (text.startswith("(") and n < 2 and "," not in text):
                return {"source": "literal", "count": n}
        if re.match(r"range\(|\d+\s*\.\.|\(\s*\d", text):
            return {"source": "range"}
        ident = re.fullmatch(r"[A-Za-z_$][\w$]*", text)
        if ident:
            name = text
            params, _ = self.params(fn)
            assigns, _ = self._detail(fn)
            last = grown = None
            for pos, names, rhs in assigns:
                if pos < before and name in names:
                    if rhs.startswith(_GROWS):        # `xs.push(x)`: an item added, not the collection's value
                        grown = pos if grown is None or pos > grown else grown
                    elif not _mentions(rhs, [name]):
                        last = (pos, rhs)
                    elif grown is None or pos > grown:
                        grown = pos
            if grown is not None and depth < 2 and (last is None or _EMPTY.match(last[1].strip())):
                # filled item by item in an earlier loop (`for rows.Next() { xs = append(xs, x) }`): where that
                # loop's items come from is where this collection comes from
                loops = self.file_loops.get(fn.file) or ()
                holder = next((i for i in self._holding(loops, grown) if loops[i].sb >= fn.sb and loops[i].eb <= fn.eb), None)
                if holder is not None and loops[holder].eb <= before:
                    up = self.loop_info(fn.file, holder)
                    got = {"source": up.get("source") or "local", "from": f"filled in the loop at line {loops[holder].line}"}
                    if up.get("driver"):
                        got["driver"] = up["driver"]
                    return got
            if last is not None and depth < 3:
                got = self._source(fn, last[1], last[0], {}, "", depth + 1)
                if got.get("source") in (None, "unknown"):
                    got = {"source": "local"}
                got.setdefault("from", " ".join(last[1].split())[: self.cfg.loop_text_chars])
                if got.get("source") in ("call", "query"):
                    self._driver(fn, last[0], last[1], got)
                return got
            if any(name in p for p in params):
                return {"source": "parameter"}
            const = self._module_const(fn.file, name)
            if const is not None:
                n = _top_level_items(const) if _LITERAL.match(const) else None
                out = {"source": "constant", "from": const[: self.cfg.loop_text_chars]}
                if n is not None:
                    out["count"] = n
                return out
            if name[:1].isupper() or name.isupper():
                return {"source": "constant"}
            return {"source": "unknown"}
        if re.search(r"\(", text):
            got = {"source": "call"}
            if depth == 0:
                self._driver(fn, before, raw, got)
            return got
        if re.fullmatch(r"[\w$]+(?:(?:\.|::|->)[\w$]+)+", text):
            last = text.split(".")[-1].split("::")[-1]
            if last.isupper() or (last[:1].isupper() and fn.lang in ("python", "rust", "java", "typescript")):
                return {"source": "constant"}
            return {"source": "field"}
        return {"source": "unknown"}

    def _module_const(self, rel: str, name: str) -> str | None:
        src = self._tree(rel)[0]
        if src is None:
            return None
        # at the left margin (a module's own names), or a `static final` field of a class
        name_b = re.escape(name.encode())
        value = rb"\s*(?::[^=\n]+)?=\s*([^\n]+(?:\n[ \t]+[^\n]+){0,12})"
        m = re.search(rb"(?m)^(?:(?:export|pub(?:\([a-z]+\))?|public|private|protected)[ \t]+)*(?:(?:const|var|let|static|final)[ \t]+)*"
                      rb"(?:[\w<>\[\],.]+[ \t]+)?" + name_b + rb"\b(?:[ \t]+[\w\[\].*]+)?" + value, src) or \
            re.search(rb"(?m)^[ \t]+(?:(?:public|private|protected)[ \t]+)?static[ \t]+final[ \t]+[\w<>\[\], .]+[ \t]+" + name_b + value, src)
        if m is None:
            return None
        return " ".join(m.group(1).decode("utf-8", "replace").split()).rstrip(";")

    def _driver(self, fn, pos: int, text: str, out: dict) -> None:
        """When the collection is the result of a call, the query behind that call: a site in this function on
        those lines, or the nearest query below a function the call names."""
        src = self._tree(fn.file)[0] or b""
        line = src.count(b"\n", 0, pos) + 1
        end = line + text.count("\n")
        here = [s for s in self.fn_sites.get(fn.id, ()) if s["line"] <= end and s.get("end_line", s["line"]) >= line
                and s.get("statement") in ("select", "unknown", "other", None, "")]
        if here:
            out["source"] = "query"
            out["driver"] = {"site_ids": [s["id"] for s in here[:3]], "hops": 0}
            return
        called = [n for n in re.findall(r"([A-Za-z_$][\w$]*)\s*(?:::<[^>]*>)?\(", text)][::-1]
        if not called:
            return
        if self._callees is None:
            callees: dict[int, list[int]] = defaultdict(list)
            for callee, cs in self.callers.items():
                for c in cs:
                    callees[c].append(callee)
            self._callees = callees
        fns = self.ix.fns
        for name in called:
            cands = [t for t in self._callees.get(fn.id, ()) if name in self._call_names(fns[t])]
            best = None
            for t in cands:
                got = self._sites_below(t)
                if got and (best is None or got[1] < best[1][1]):
                    best = (t, got)
            if best is not None:
                t, (ids, hops, unsure) = best
                out["source"] = "query"
                out["driver"] = {"site_ids": ids[:3], "via": fns[t].symbol or fns[t].name, "hops": hops + 1}
                if len(ids) > 3:
                    out["driver"]["site_count"] = len(ids)
                if unsure or self.ix.guessed.get((t, fn.id)) or len(cands) > 1:
                    out["driver"]["verified"] = False
                return

    def _sites_below(self, fid: int):
        """The nearest read queries at or below a function: (site ids, hops, went through a guessed call)."""
        got = self._below.get(fid)
        if got is not None:
            return got or None
        seen = {fid: (0, False)}
        todo = deque([fid])
        found: list[str] = []
        level, unsure_any = None, False
        guessed = self.ix.guessed
        while todo:
            f = todo.popleft()
            d, unsure = seen[f]
            if level is not None and d > level:
                break
            reads = [s for s in self.fn_sites.get(f, ()) if s.get("statement") in ("select", "unknown", "other", None, "")]
            if reads:
                level = d
                unsure_any = unsure_any or unsure
                found.extend(s["id"] for s in reads)
                continue
            if d >= self.cfg.loop_driver_depth or len(seen) >= self.cfg.loop_driver_nodes:
                continue
            for t in self._callees.get(f, ()):
                if t not in seen:
                    seen[t] = (d + 1, unsure or bool(guessed.get((t, f))))
                    todo.append(t)
        got = (found, level, unsure_any) if found else ()
        self._below[fid] = got
        return got or None

    # ---- detail: does the loop variable reach the query --------------------------------
    def _flow(self, path, k: int, info: dict):
        """Names of path[0] (the query's function) that may derive from the loop of path[k]: a set, or None
        when a hop could not be read."""
        fns = self.ix.fns
        fk = fns[path[k]]
        seed = info.get("_seed") or set()
        top = k
        if not seed and info.get("form") == "callback" and k >= 1:
            # a function handed over by name (`xs.map(fetchOne)`): the item is its first parameter
            callee = fns[path[k - 1]]
            params, _ = self.params(callee)
            if not params or not params[0]:
                return None
            tainted, top = self._closure(callee, set(params[0])), k - 1
        elif not seed:
            return None if info.get("form") in ("unknown",) else set()
        else:
            tainted = self._closure(info.get("_fn") or fk, seed)
        lo, hi = info["_range"]
        for j in range(top, 0, -1):
            caller, callee = fns[path[j]], fns[path[j - 1]]
            if callee.lex is caller and callee.inline:
                tainted = self._closure(callee, tainted)       # a closure sees its parent's names
                continue
            _, calls = self._detail(caller)
            names = self._call_names(callee)
            occ = [c for c in calls if c[1] in names]
            if j == k:
                occ = [c for c in occ if lo <= c[0] < hi] or occ
            if not occ:
                if callee.lex is caller:
                    tainted = self._closure(callee, tainted)
                    continue
                # handed over by name (`xs.map(fetchOne)`): the item is the first parameter
                params, _ = self.params(callee)
                if j == k and info.get("form") == "callback" and params:
                    tainted = self._closure(callee, set(params[0]))
                    continue
                # named but not called here (a table of functions, a callback argument): the call is somewhere
                # this does not follow, so only a parameter with the same name as a derived value is carried
                same = {n for p in params for n in p if n in tainted}
                if not same:
                    return None
                tainted = self._closure(callee, same)
                continue
            params, recv_name = self.params(callee)
            nxt: set[str] = set()
            for _, _, recv, texts, kws in occ:
                shift = 0
                if callee.lang == "rust" and callee.method and not recv and len(texts) == len(params) + 1:
                    shift = 1
                    if _mentions(texts[0], tainted) and recv_name:
                        nxt.add(recv_name)
                if recv and recv_name and _mentions(recv, tainted):
                    nxt.add(recv_name)
                for i, text in enumerate(texts[shift:]):
                    if not _mentions(text, tainted):
                        continue
                    kw = kws[i + shift]
                    if kw:
                        nxt.add(kw)
                    elif params:
                        nxt.update(params[min(i, len(params) - 1)])
            if callee.lex is caller:
                nxt |= tainted
            if not nxt:
                # at the loop's own call this is a fact (nothing of the item is handed down); further down the
                # names were lost on the way (a lookup, a field, a callback), which is not knowing
                return set() if j == top else None
            tainted = self._closure(callee, nxt)
        return tainted

    def _site_text(self, s: dict) -> str:
        src = self._tree(s["file"])[0]
        if src is None:
            return s.get("expr") or ""
        a = self._line_byte(s["file"], s["line"])
        b = self._line_byte(s["file"], s.get("end_line", s["line"]) + 1)
        if b <= a:
            b = len(src)
        return src[a:b].decode("utf-8", "replace") + " " + (s.get("expr") or "")

    def _site_pos(self, s: dict) -> int:
        """The byte the query's call starts at, as near as the site record says: its line, then its callee."""
        a = self._line_byte(s["file"], s["line"])
        src = self._tree(s["file"])[0]
        if src is None:
            return a
        b = self._line_byte(s["file"], s.get("end_line", s["line"]) + 1)
        if b <= a:
            b = len(src)
        line_end = src.find(b"\n", a)
        sink = (s.get("sink") or "").split("(")[0].strip()
        for needle in (sink, sink.split(".")[-1]):
            if needle:
                at = src.find(needle.encode(), a, b)
                if at >= 0:
                    return at
        text = src[a: line_end if line_end >= 0 else len(src)]
        return a + (len(text) - len(text.lstrip()))

    def _named_only(self, path, upto: int) -> int:
        """The first hop (1..upto) of a path where the caller names the function without calling it (a callback
        registered, a table of functions): 0 when every hop is a call. Such a hop says the function is reachable
        from there, not that it runs there."""
        fns = self.ix.fns
        for j in range(1, upto + 1):
            key = (path[j], path[j - 1])
            got = self._ref_hop.get(key)
            if got is None:
                caller, callee = fns[path[j]], fns[path[j - 1]]
                handed = any(self.file_loops[r[0]][r[1]].callback and self.file_loops[r[0]][r[1]].eb - self.file_loops[r[0]][r[1]].sb < 2
                             for chain in self.chains(path[j], path[j - 1]) for r in chain)
                if callee.lex is caller or handed:      # a closure, or `xs.map(fetchOne)`: the iterator calls it per item
                    got = False
                else:
                    try:
                        names = self._call_names(callee)
                        got = not any(c[1] in names for c in self._detail(caller)[1])
                    except Exception:
                        got = False
                self._ref_hop[key] = got
            if got:
                return j
        return 0

    def _public(self, info: dict, hop: int, uses, unsure: bool, path=None) -> dict:
        out = {"hop": hop}
        out.update({k: v for k, v in info.items() if not k.startswith("_")})
        out["uses_loop_var"] = uses
        named = self._named_only(path, hop) if path is not None and hop else 0
        if named:
            out["named_not_called_at_hop"] = named
        if unsure or named:
            out["verified"] = False
        return out

    def _uses(self, s: dict, path, k: int, info: dict, cache: dict | None = None, key=None):
        try:
            if cache is not None and key in cache:
                tainted = cache[key]
            else:
                tainted = self._flow(path, k, info)
                if cache is not None:
                    cache[key] = tainted
        except Exception:
            if _debug():
                raise
            self.scan_errors += 1
            return None
        if tainted is None:
            return None
        if not tainted:
            return False
        if _mentions(self._site_text(s), tainted):
            return True
        return False if k <= 1 else None       # far below the loop a miss is more often a lost name than a fact

    def _own_loops(self, s: dict, fn) -> list[tuple[str, int]]:
        """Loops of the site's own function that hold the query, innermost first."""
        loops = self.file_loops.get(s["file"])
        if not loops or fn is None or s.get("kind") == "sql_file":
            return []
        pos = self._site_pos(s)
        if not (fn.sb <= pos < fn.eb):
            return []
        own = [(s["file"], i) for i in self._holding(loops, pos)
               if loops[i].sb >= fn.sb and loops[i].eb <= fn.eb and not (loops[i].sb == fn.sb and loops[i].eb == fn.eb)]
        if not own and s.get("in_loop") and any(lp.ex_sb <= pos < lp.ex_eb for lp in loops if lp.sb <= pos < lp.eb):
            s["loop_collection"] = True     # the query is what a loop iterates over: it runs once, before the loop
        return own

    # ---- output -----------------------------------------------------------------------
    def attach(self, s: dict, origin: dict, path) -> None:
        """`loop_context` of one listed origin: the loops of callers its path passes through (hop 1 and up), nearest first."""
        if not self.on or not path:
            return
        started = time.monotonic()
        try:
            guessed = self.ix.guessed
            out = []
            # the loops of the query's own function (hop 0) are the same on every path: they are listed once,
            # on the site, and an origin lists what its own path adds above them
            unsure = False
            for j in range(1, len(path)):
                unsure = unsure or bool(guessed.get((path[j - 1], path[j])))
                for ref in self.edge(path[j], path[j - 1]):
                    info = self.loop_info(*ref)
                    out.append(self._public(info, j, self._uses(s, path, j, info), unsure, path))
            if out:
                out.sort(key=by_relevance)
                if len(out) > self.cfg.max_loops:      # the cap is a setting; the full number stays
                    origin["loop_count"] = len(out)
                    out = out[:self.cfg.max_loops]
                origin["loop_context"] = out
        except Exception:
            if _debug():
                raise
            self.scan_errors += 1
        self.seconds += time.monotonic() - started

    def site(self, s: dict, fn, starts=()) -> None:
        """`loop_context`, `loop_count` and `loop_depth` of a site: every loop found above it, nearest first."""
        if not self.on:
            return
        started = time.monotonic()
        try:
            self._site(s, fn, starts)
        except Exception:
            if _debug():
                raise
            self.scan_errors += 1
        self.seconds += time.monotonic() - started

    def _carried(self, c: dict) -> dict:
        """A loop discover read where the source has none (`orm.rows_loops`); its driver is the read on the line named."""
        rec = {"hop": 0, "file": c["file"], "line": int(c.get("line") or 0), "function": c.get("function", ""), "kind": "per-item",
               "kind_basis": c.get("basis") or "a framework runs it once per row", "form": "framework", "source": "framework",
               "vars": [c["var"]] if c.get("var") else [], "uses_loop_var": bool(c.get("uses_row"))}
        d = c.get("driver")
        if d:
            if self._by_line is None:
                self._by_line = defaultdict(list)
                for s in self._sites:
                    if s.get("statement") == "select":
                        self._by_line[(s["file"], s["line"])].append(s["id"])
            ids = self._by_line.get((d[0], int(d[1])))
            if ids:
                rec["source"], rec["driver"] = "query", {"site_ids": ids[:3], "hops": 0}
        return rec

    def _site(self, s: dict, fn, starts) -> None:
        fns = self.ix.fns
        out: list[dict] = []
        own: list[tuple[str, int]] = []
        seen_refs: set = set()
        framework = 0
        if fn is not None:
            own = self._own_loops(s, fn)
            for ref in own:
                info = self.loop_info(*ref)
                out.append(self._public(info, 0, self._uses(s, (fn.id,), 0, info), False))
                seen_refs.add(ref)
        carried = [c for c in (s.get("orm") or {}).get("rows_loops") or () if isinstance(c, dict) and c.get("file")]
        framework_rows = [c for c in carried if not c.get("source_loop")]
        if not own and framework_rows:
            # no loop in the source, and discover read the rows the framework walks (orm_drf.py): a serializer handed a
            # queryset with many=True, or a nested many=True field. The loop is that call, read from the code.
            out.extend(self._carried(c) for c in framework_rows)
            framework = len(framework_rows)
        elif not own and _PER_ROW_NOTE.search((s.get("orm") or {}).get("notes") or ""):
            # no loop in the source: the translator saw a method a framework calls once per row of a list (a
            # serializer's field method, a GraphQL resolver). The loop is the framework's, so it is stated as a guess.
            out.append({"hop": 0, "file": s["file"], "line": s["line"], "function": s.get("symbol", ""), "kind": "per-item",
                        "kind_basis": "a method the framework calls once per row", "form": "framework", "source": "framework",
                        "uses_loop_var": True, "verified": False})
            framework = 1
        roots = [fn.id] if fn is not None and not fn.module else [i for i in starts if i is not None]
        if fn is not None and fn.module and fn.id in self._hits:
            roots.append(fn.id)
        hits = []
        for r in dict.fromkeys(roots):
            hits.extend(self._hits.get(r, ()))
        hits.sort(key=lambda h: (h[0], h[1], h[2]))
        sure = {(c["file"], int(c.get("line") or 0)) for c in carried if c.get("source_loop")}
        if sure:        # discover typed the loop's row and the method called on it: the call to it is not a guess
            hits = [(h, u and (ref[0], self.file_loops[ref[0]][ref[1]].line) not in sure, ref, p) for h, u, ref, p in hits]
        total = len(own) + framework
        depth = len(own) + framework
        cache = self._flow_cache = getattr(self, "_flow_cache", {})
        # every loop above the site is described (a description is kept per loop), so that the ones listed are
        # the most relevant, not the first max_loops by distance; only the listed ones get the data-flow check
        kinds: Counter = Counter(info.get("kind", "unknown") for info in (self.loop_info(*ref) for ref in own))
        driven = sum(1 for ref in own if self.loop_info(*ref).get("source") == "query")
        if framework:
            kinds["per-item"] += framework
        found: list[tuple] = []
        for hop, unsure, ref, path in hits:
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            total += 1
            # the loops below this one on the same path: what it multiplies
            inner, nest = [], len(own) + 1
            for j in range(1, len(path)):
                chains = self.chains(path[j], path[j - 1])
                if j == len(path) - 1:      # the loop's own function: only what is inside it there
                    chain = next((ch for ch in chains if ref in ch), ())
                    below = chain[:chain.index(ref)] if ref in chain else ()
                    inner.extend(below)
                    nest += len(below)
                elif chains:                # two loops side by side in one function are both below, one deep
                    inner.extend(dict.fromkeys(r for ch in chains for r in ch))
                    nest += max(len(ch) for ch in chains)
            depth = max(depth, nest)
            info = self.loop_info(*ref)
            kinds[info.get("kind", "unknown")] += 1
            driven += info.get("source") == "query"
            found.append((relevance(info), hop, 0 if info.get("source") == "query" else 1, len(found), unsure, ref, path, inner))
        found.sort(key=lambda f: f[:4])
        # the query's own loops stay listed; the rest of the room goes to the most relevant loops of the callers
        for _, hop, _, _, unsure, ref, path, inner in found[:max(self.cfg.max_loops - len(out), 0)]:
            info = self.loop_info(*ref)
            rec = self._public(info, hop, self._uses(s, path, len(path) - 1, info, cache, (path, ref)), unsure, path)
            rec["path"] = [fns[i].symbol or fns[i].name for i in path]
            if any(fns[i].name in _CTOR_NAMES for i in path[:-1]):
                rec["note"] = "the path goes through a constructor: once per object built, which may be once per process"
            if inner or own:
                rec["inner"] = [f"{r[0]}:{self.file_loops[r[0]][r[1]].line}" for r in own + inner]
            out.append(rec)
        if len(cache) > 50000:
            cache.clear()
        if out:
            out.sort(key=by_relevance)        # stable: equal loops keep the order found
            s["loop_context"] = out
            s["loop_count"] = total
            s["loop_depth"] = depth
            s["loop_summary"] = loop_summary(out[0], kinds, total, driven)

    def summary(self, sites: list[dict]) -> dict:
        if not self.on:
            return {"enabled": False}
        live = [s for s in sites if not s.get("is_test")]
        with_ctx = [s for s in live if s.get("loop_context")]
        nearest = Counter()
        nearest_hops = Counter()
        relevant = Counter()
        any_kind = Counter()
        same_fn = Counter()
        depends = Counter()
        driven = 0
        for s in with_ctx:
            ctx = s["loop_context"]                  # most relevant first
            near = min(ctx, key=lambda c: c["hop"])
            nearest[near["kind"]] += 1
            nearest_hops[str(near["hop"])] += 1
            relevant[ctx[0]["kind"] + (" driven by a query" if ctx[0].get("source") == "query" else "")] += 1
            for k in {c["kind"] for c in ctx}:
                any_kind[k] += 1
            if any(c.get("driver") for c in ctx):
                driven += 1
            u = near.get("uses_loop_var")
            depends["yes" if u else ("unknown" if u is None else "no")] += 1
        for s in live:
            if s.get("in_loop"):
                own = [c for c in s.get("loop_context") or () if c["hop"] == 0]
                same_fn[own[0]["kind"] if own else ("is the loop's collection" if s.get("loop_collection") else "not located")] += 1
        return {
            "seconds": round(self.seconds, 1),
            "loops_in_source": sum(len(v) for v in self.file_loops.values()),
            "sites_with_loop_context": len(with_ctx),
            "sites_in_caller_loop_only": sum(1 for s in with_ctx if not s.get("in_loop") and min(c["hop"] for c in s["loop_context"]) > 0),
            "by_loop_depth": {str(k): v for k, v in sorted(Counter(s.get("loop_depth", 0) for s in live).items())},
            "by_nearest_hop": dict(sorted(nearest_hops.items(), key=lambda kv: int(kv[0]))),
            "by_nearest_kind": dict(nearest.most_common()),
            "by_most_relevant_kind": dict(relevant.most_common()),      # what `loop_summary` and `loop_context[0]` show
            "by_kind": dict(any_kind.most_common()),
            "nearest_uses_loop_var": dict(depends.most_common()),
            "sites_driven_by_a_query": driven,
            "same_function_in_loop_by_kind": dict(same_fn.most_common()),
            "errors": self.scan_errors,
            "settings": {"loop_depth": self.cfg.loop_depth, "max_loops": self.cfg.max_loops},
        }
