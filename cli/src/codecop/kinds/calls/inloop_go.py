"""Calls in a loop for Go (scenario `calls_in_loop`, docs/kinds.md 9): a blocking HTTP call per item of a `for` loop, one
after another. tree-sitter and text only; nothing is compiled or run.

What counts as an HTTP call, read through the client object rather than a list of names:
  net/http  `http.Get/Head/Post/PostForm`, `http.DefaultClient.<verb>`; `x.Do(req)` where `req` comes from
            `http.NewRequest[WithContext]` in the same function (whatever type `x` is: a wrapper or an interface that takes
            an `*http.Request` is an HTTP client); `x.Get/Head/Post(...)` where `x` is declared an `http.Client` in the file.
  resty     a request chain `x.R()...Get/Head/Post/Put/Patch/Delete/Execute/Send(...)` in a file that imports go-resty.
            Replayed as net/http, which resty wraps.

A loop with a range clause or a counter is per item; a bare `for { }` or a condition-only loop is a retry, poll or
pagination loop (set aside). A call already inside a `go func` or a function literal (an errgroup, a worker) is not a site.
Independence follows the kind's rules, with Go's idiom read as it is meant: `return` or `break` inside `if err != nil { }`
is the error path, not a loop that stops at a result.
"""

from __future__ import annotations

import re

from .extract import RETRY_NAMES, _go_fn
from ..regex.extract import _ancestors, _line, _t, _walk

TRIGGER = re.compile(r"\"net/http\"|go-resty/resty")
PKG_CALLS = {"http.Get": "get", "http.Head": "head", "http.Post": "post", "http.PostForm": "post", "http.DefaultClient.Get": "get",
             "http.DefaultClient.Head": "head", "http.DefaultClient.Post": "post", "http.DefaultClient.PostForm": "post"}
CLIENT_VERBS = {"Get": "get", "Head": "head", "Post": "post", "PostForm": "post"}
RESTY_VERBS = {"Get": "get", "Head": "head", "Post": "post", "Put": "put", "Patch": "patch", "Delete": "delete", "Options": "options",
               "Execute": "unknown", "Send": "unknown"}
WRITES = {"post", "put", "patch", "delete"}
NEW_REQUEST = r"http\.NewRequest(?:WithContext)?\(\s*(?:[^,]+,\s*)??(?:http\.Method(\w+)|\"(\w+)\")"


def _request_verb(fn_text: str, var: str) -> str | None:
    """The method of the request `var` is built with in this function: a verb, 'unknown' (not a literal), None (not a request)."""
    m = re.search(rf"\b{re.escape(var)}\s*(?:,\s*\w+)?\s*:?=\s*(http\.NewRequest(?:WithContext)?\(.*)", fn_text)
    if not m:
        return None
    v = re.match(NEW_REQUEST, m.group(1))
    return (v.group(1) or v.group(2)).lower() if v else "unknown"


def _classify(n, src: str, fn_text: str, resty: bool) -> tuple[str, str, str]:
    """(call name, verb, lib) of an HTTP call, ('', '', '') for anything else."""
    f = n.child_by_field_name("function")
    ft = re.sub(r"\s+", "", _t(f))
    if ft in PKG_CALLS:
        return ft, PKG_CALLS[ft], "net/http"
    if f is None or f.type != "selector_expression":
        return "", "", ""
    recv, field = _t(f.child_by_field_name("operand")), _t(f.child_by_field_name("field"))
    args = n.child_by_field_name("arguments")
    a = args.named_children if args is not None else []
    if resty and field in RESTY_VERBS and re.search(r"\.R\(\)", re.sub(r"\s+", "", recv)):
        return f"resty.{field}", RESTY_VERBS[field], "resty"
    if ft == "http.DefaultClient.Do" or field == "Do":
        verb = _request_verb(fn_text, _t(a[0])) if len(a) == 1 and a[0].type == "identifier" else None
        if verb is None and ft != "http.DefaultClient.Do":
            return "", "", ""
        return ("http.DefaultClient.Do" if ft.startswith("http.") else "http.Client.Do"), verb or "unknown", "net/http"
    if field in CLIENT_VERBS:
        name = re.escape(recv.split(".")[-1])
        if re.search(rf"\b{name}\s*(?::=|=)\s*&?http\.Client\{{|\b{name}\s+\*?http\.Client\b|\b{name}\s*(?::=|=)\s*http\.DefaultClient\b", src):
            return f"http.Client.{field}", CLIENT_VERBS[field], "net/http"
    return "", "", ""


def _error_path(node, stop) -> bool:
    """`node` (a return or break) sits in an `if err != nil { }` block inside the loop: the error path."""
    for a in _ancestors(node):
        if a == stop:
            return False
        if a.type == "if_statement" and re.search(r"\berr\w*\s*!=\s*nil|\bctx\.Err\(\)", _t(a.child_by_field_name("condition"))):
            return True
    return False


def _inner(node, body) -> bool:
    """A return in a function literal, or a break of a switch, a select or a nested loop: it does not stop this loop."""
    inner = ("func_literal",) if node.type == "return_statement" else \
        ("func_literal", "expression_switch_statement", "type_switch_statement", "select_statement", "for_statement")
    for a in _ancestors(node):
        if a == body:
            return False
        if a.type in inner:
            return True
    return False


def go_loop_sites(rel: str, src: str, tree, lines: list[str]) -> list[dict]:
    if not TRIGGER.search(src):
        return []
    resty = "go-resty/resty" in src
    out: list[dict] = []
    seen: set = set()
    for n in _walk(tree.root_node):
        if n.type != "call_expression":
            continue
        loop, lit = None, False
        for anc in _ancestors(n):
            if anc.type in ("function_declaration", "method_declaration"):
                break
            if anc.type == "func_literal" and loop is None:
                lit = True          # already handed to a goroutine, an errgroup or a callback: not one after another here
                break
            if loop is None and anc.type == "for_statement":
                loop = anc
        if loop is None or lit:
            continue
        fn, fname = _go_fn(n)
        if fn is None:
            continue
        call, verb, lib = _classify(n, src, _t(fn), resty)
        if not call or (loop.id, call) in seen:
            continue
        seen.add((loop.id, call))
        body = loop.child_by_field_name("body")
        head = _t(loop)[: max(0, len(_t(loop)) - len(_t(body)))]
        per_item = any(c.type in ("range_clause", "for_clause") for c in loop.children)
        aside, why = "", ""
        if not per_item or RETRY_NAMES.search(head):
            aside = "a retry, poll or pagination loop"
        if not aside:
            stops = [x for x in _walk(body) if x.type in ("return_statement", "break_statement") and not _error_path(x, loop)
                     and not _inner(x, body)]
            used = set(re.findall(r"\b([A-Za-z_]\w*)\b", _t(n.child_by_field_name("arguments"))))
            carried = set()
            for x in _walk(body):
                if x.type == "assignment_statement" and (x.start_byte > n.end_byte or _t(x.child_by_field_name("operator")) != "="):
                    carried |= set(re.findall(r"\b([A-Za-z_]\w*)\b", _t(x.child_by_field_name("left"))))
                elif x.type in ("inc_statement", "dec_statement"):
                    carried |= set(re.findall(r"\b([A-Za-z_]\w*)\b", _t(x)))
            hit = sorted((used & carried) - {"err", "_", "ctx"})
            if stops:
                why = "the loop stops at a result (break or return): the calls after it are not made"
            elif re.search(r"\btime\.Sleep\(|\btime\.After\(|\.Wait\(ctx\)", _t(body)):
                why = "the loop sleeps between calls (paced on purpose)"
            elif verb in WRITES:
                why = f"the calls write ({verb.upper()}): whether their order matters is not shown"
            elif verb == "unknown":
                why = "the request's method is set elsewhere: whether the calls write is not shown"
            elif hit:
                why = f"each call uses a value the turn before set ({', '.join(hit)[:60]})"
        ln = _line(n)
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        out.append({"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "go", "runtime": "go", "symbol": fname,
                    "scenario": "calls_in_loop", "call": call, "text": f"calls_in_loop:{call}:{code}", "code": code, "in_async": False,
                    "function": fname, "in_function": True, "lib": lib, "verb": verb, "sdk": "", "mode": "sync", "batch": False,
                    "independent": not why, "dependent_why": why, "items_code": None, "loop_line": loop.start_point[0] + 1,
                    "loop": "each" if not aside else "retry", "aside": aside, "replay": True, "kwargs": {}, "dynamic": []})
    return out


__all__ = ["go_loop_sites"]
