"""Discovery of the llm kind for Rust (tree-sitter; nothing is built or run). The same sites as the Python and TypeScript
readers (extract.py, node_extract.py), so prompt.py, room.py and the rules read them unchanged:

  json      a `serde_json::json!({...})` body shaped like a model request (`model` with `messages` / `input` / `contents` /
            `prompt` / `system`, or an output limit with one of those), sent by the function or handed to one that sends it
  struct    a struct literal with those fields (`ChatRequest { model, messages, max_tokens: Some(300), .. }`, serde renames read)
  builder   a builder of an LLM crate: async-openai `CreateChatCompletionRequestArgs::default().model(..).max_tokens(..)`
            (chained or on a variable across statements), rig `client.agent(model).preamble(..).max_tokens(..)`, the anthropic
            crates' request builders, genai `client.exec_chat(model, ChatRequest::new(..), Some(&ChatOptions..))`
  wrapper   the callers of a function that sends one of the above with a system prompt, message list, model or limit it is
            handed (tied by `self.`/`Self::` in the same impl type, the same file, a `use`, or a name defined once or only by
            impls of one trait), followed up to `HOPS` hops while each hands its own parameters on

What a reply cut at its limit does next is read where the reply ends up: a function that hands the reply back (the
response, its text, or the text with its stats) is followed to its callers, and a check of why it stopped anywhere on that
path counts for every caller after it. Values are read through `let`s, consts and statics, `format!`/`concat!`/
`include_str!`, repo functions that return them (with the caller's arguments), and a configured model's code default (a
struct field's initialiser, a `DEFAULT_*MODEL` const).
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import is_test_path, read_text
from ..regex.extract import _ancestors, _t, _walk, parser, vendored
from . import jsontext as J, prompt as P, replyflow as RF

TRIGGER = re.compile(r"json!|async_openai|anthropic|openai|genai|\brig(?:_core)?::|ollama|max_tokens|max_completion_tokens|maxOutputTokens|"
                     r"chat/completions|v1/messages|generateContent|exec_chat|CreateChatCompletion|/embeddings\b|/api/embed\b")
CRATES = re.compile(r"\buse\s+(async_openai|anthropic\w*|genai|rig|ollama_rs|openai_api_rs|openai\w*|clust|misanthropic|mistralai_client|"
                    r"llm_chain|langchain_rust|gemini\w*|claude\w*|kalosm|llm)\b")
ENDPOINTS = ((re.compile(r"/v1/messages\b"), "anthropic"), (re.compile(r"/chat/completions\b"), "openai_chat"),
             (re.compile(r"/responses\b"), "openai_responses"), (re.compile(r":(?:stream)?[gG]enerateContent\b"), "gemini"))
CAP_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens", "maxTokens", "num_predict", "max_tokens_to_sample")
SHAPE_KEYS = {"messages", "input", "contents", "prompt", "system", "preamble"}
STRUCT_KEYS = ("response_format", "tools", "tool_choice", "functions", "responseSchema", "response_schema", "responseMimeType",
               "response_mime_type", "format", "json_schema")
THINK_KEYS = ("thinking", "reasoning_effort", "reasoning", "thinkingConfig", "thinking_config", "reasoningEffort")
THINK_OFF = re.compile(r"""^(null|None|false|0|"?(none|disabled|off|minimal)"?)$|"type"\s*:\s*"(disabled)"|budget\w*"?\s*:\s*0\b|(::|^)(None|Disabled)\b""", re.I)
MODEL_LIKE = re.compile(r"^[a-z@][\w.:/@-]*\d[\w.:/@-]*$")
TEXT_USE = re.compile(r"choices|/content\b|\"content\"|\.content\b|\"text\"|\.text\b(?!\s*\()|output_text|candidates|text_of\b|first_text|"
                      r"\.message\b|\.completion\b|content_text|\[\"output\"\]")
PARSE = re.compile(r"serde_json::from_(?:str|slice|value)\b|\bfrom_str::<|\bjson5::from_str|serde_yaml::from_str|\.parse::<")
FINISH = re.compile(r"finish_reason|stop_reason|finishReason|stopReason|FinishReason|StopReason|incomplete_details|"
                    r"\.status\s*[!=]=\s*\"(?:incomplete|completed)\"|\.is_truncated\(\)")
# A branch taken when the HTTP status is not a success: what it parses is the provider's error body, not the reply.
ERR_STATUS = re.compile(r"!\s*[\w.]*(?:\(\))?\.?is_success\(\)|\bis_(?:client|server)_error\(\)|"
                        r"\bstatus\w*(?:\(\))?(?:\.as_u16\(\))?\s*(?:!=\s*(?:200|StatusCode::OK|reqwest::StatusCode::OK)\b|>=\s*[45]00\b)")
OTHER_STOP = re.compile(r"\"(refusal|tool_use|tool_calls|function_call|content_filter|safety|pause_turn|SAFETY|RECITATION)\"|"
                        r"::(Refusal|ToolUse|ToolCalls|FunctionCall|ContentFilter|Safety)\b")
CUT_STOP = re.compile(r"\"(length|max_tokens|MAX_TOKENS|stop|end_turn|STOP)\"|::(Length|MaxTokens|Stop|EndTurn)\b")
UNWRAP = {"to_string", "to_owned", "into", "clone", "as_str", "as_ref", "trim", "as_deref", "to_vec", "unwrap", "unwrap_or_default",
          "expect", "borrow", "deref", "as_slice", "iter", "cloned", "collect"}
HOPS = 5
MEDIA_TYPE = re.compile(r"\b\w*(Speech|Image|Transcription|Translation|Embedding|Audio)\w*(Request|Args)\b")
MAX_DEPTH = 5


def _marked_test(a) -> bool:
    """A `#[cfg(test)]` module, a `#[test]` function or an item compiled only for tests."""
    p = a.prev_named_sibling
    while p is not None and p.type == "attribute_item":
        if re.search(r"cfg\([^\n]*\btest\b|^#\[(tokio::)?test\b|#\[test\]", _t(p)):
            return True
        p = p.prev_named_sibling
    return False


def _unq(n) -> str | None:
    if n is None:
        return None
    if n.type == "string_literal":
        out = []
        for c in n.named_children:
            t = _t(c)
            if c.type == "escape_sequence":
                t = {"\\n": "\n", "\\t": "\t", "\\\"": "\"", "\\\\": "\\", "\\'": "'", "\\r": ""}.get(t, "" if t.startswith("\\\n") else t)
            out.append(t)
        return "".join(out)
    if n.type == "raw_string_literal":
        m = re.match(r'^r(#*)"(.*)"\1$', _t(n), re.S)
        return m.group(2) if m else None
    return None


class Mod:
    def __init__(self, repo: "Repo", rel: str, src: str):
        self.repo, self.rel, self.src = repo, rel, src
        self.b = src.encode("utf-8", "replace")
        self.tree = parser("rust").parse(self.b)
        self.funcs: dict[str, list] = {}
        self.consts: dict[str, object] = {}
        self.uses = {}
        for m in re.finditer(r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", src):
            for leaf in re.findall(r"([\w:]+)(?:\s+as\s+(\w+))?", m.group(1)):
                if leaf[0]:
                    self.uses[leaf[1] or leaf[0].split("::")[-1]] = leaf[0]
        self.tests = []
        for n in _walk(self.tree.root_node):
            if n.type in ("mod_item", "function_item", "impl_item") and _marked_test(n):
                self.tests.append((n.start_byte, n.end_byte))
        for n in _walk(self.tree.root_node):
            if n.type == "call_expression":
                f = n.child_by_field_name("function")
                nm = _t(f.child_by_field_name("field")) if f is not None and f.type == "field_expression" else \
                    _t(f).split("::")[-1].split("<")[0] if f is not None else ""
                repo._calls.setdefault(nm, []).append((self, n))
            if n.type == "function_item" and not self.in_test(n):
                self.funcs.setdefault(_t(n.child_by_field_name("name")), []).append(n)
            elif n.type in ("const_item", "static_item") and not self.in_test(n):
                self.consts[_t(n.child_by_field_name("name"))] = n.child_by_field_name("value")
            elif n.type == "struct_item" and not self.in_test(n):
                repo.structs.setdefault(_t(n.child_by_field_name("name")), []).append((self, n))
            elif n.type == "struct_expression" and not self.in_test(n):
                nm = _t(n.child_by_field_name("name")).split("<")[0].split("::")[-1]
                if nm == "Self":
                    nm = _impl_type(n) or nm
                repo.inits.setdefault(nm, []).append((self, n))

    def in_test(self, n) -> bool:
        return any(a <= n.start_byte < b for a, b in self.tests)

    def line(self, n) -> int:
        return n.start_point[0] + 1

    def where(self, n) -> str:
        return f"{self.rel}:{self.line(n)}"


def _impl_type(n) -> str:
    for a in _ancestors(n):
        if a.type == "impl_item":
            t = _t(a.child_by_field_name("type"))
            return re.sub(r"<.*", "", t).split("::")[-1]
    return ""


def _impl_trait(n) -> str:
    for a in _ancestors(n):
        if a.type == "impl_item":
            return re.sub(r"<.*", "", _t(a.child_by_field_name("trait"))).split("::")[-1]
    return ""


def _fn_of(n):
    for a in _ancestors(n):
        if a.type == "function_item":
            return a
    return None


def _params(fn) -> list[str]:
    ps = fn.child_by_field_name("parameters") if fn is not None else None
    out = []
    for p in (ps.named_children if ps is not None else []):
        if p.type == "parameter":
            pat = p.child_by_field_name("pattern")
            nm = [x for x in _walk(pat) if x.type == "identifier"] if pat is not None else []
            out.append(_t(nm[-1]) if nm else "_")
    return out


def _param_type(fn, name: str) -> str:
    ps = fn.child_by_field_name("parameters") if fn is not None else None
    for p in (ps.named_children if ps is not None else []):
        if p.type == "parameter" and re.search(rf"\b{re.escape(name)}\b", _t(p.child_by_field_name("pattern"))):
            return _t(p.child_by_field_name("type"))
    return ""


class Repo:
    def __init__(self, root: Path, files: list[str]):
        self.root = root
        self.structs: dict[str, list] = {}
        self.inits: dict[str, list] = {}
        self.mods: list[Mod] = []
        self._calls: dict[str, list] = {}
        self._reparsed: dict[str, object] = {}
        self.keep: list = []
        for rel in files:
            src = read_text(root / rel)
            if not src or vendored(rel, src):
                continue
            try:
                self.mods.append(Mod(self, rel, src))
            except (RecursionError, ValueError):
                continue
        self.fn_index: dict[str, list] = {}
        self.traits: set[str] = set()
        for m in self.mods:
            for nm, fns in m.funcs.items():
                for f in fns:
                    self.fn_index.setdefault(nm, []).append((m, f))
                    self.traits.add(_impl_trait(f))

    def reparse(self, text: str):
        """An expression's text (a value inside a `json!` token tree) as a syntax tree."""
        if text not in self._reparsed:
            tree = parser("rust").parse(b"fn __v() { let __v = " + text.encode("utf-8", "replace") + b"; }")
            self.keep.append(tree)
            let = next((x for x in _walk(tree.root_node) if x.type == "let_declaration"), None)
            self._reparsed[text] = let.child_by_field_name("value") if let is not None else None
        return self._reparsed[text]

    def const(self, m: Mod, name: str):
        if name in m.consts:
            return m, m.consts[name]
        hits = [(o, o.consts[name]) for o in self.mods if name in o.consts]
        if len(hits) == 1 or (hits and name in m.uses):
            return hits[0]
        return None

    def calls_named(self, name: str) -> list:
        return self._calls.get(name, [])

    def lets(self, m: Mod, fn) -> list:
        key = (m.rel, fn.start_byte)
        if not hasattr(self, "_lets"):
            self._lets: dict = {}
        if key not in self._lets:
            self._lets[key] = [x for x in _walk(fn) if x.type == "let_declaration"]
        return self._lets[key]

    def recv_type(self, m: Mod, fn, e, depth: int = 0) -> str:
        """The repository type (struct or trait name) an expression holds, read from declarations: `self`, a field, a
        parameter, a `let` (its annotation or value), a method's return type."""
        if e is None or depth > 12:
            return ""
        t = e.type
        known = lambda ty: _type_name(self, ty) or next((x for x in reversed(re.findall(r"\b([A-Z]\w*)\b", ty or "")) if x in self.traits), "")
        if t in ("try_expression", "await_expression", "parenthesized_expression", "reference_expression"):
            inner = e.child_by_field_name("value") or (e.named_children[0] if e.named_children else None)
            return self.recv_type(m, fn, inner, depth + 1)
        if t == "self":
            return _impl_type(e) if fn is not None else ""
        if t == "identifier" and fn is not None:
            nm = _t(e)
            for x in reversed(self.lets(m, fn)):
                if x.end_byte <= e.start_byte and re.fullmatch(rf"(mut\s+)?{re.escape(nm)}", _t(x.child_by_field_name("pattern"))):
                    ty = x.child_by_field_name("type")
                    return known(_t(ty)) if ty is not None else self.recv_type(m, fn, x.child_by_field_name("value"), depth + 1)
            return known(_param_type(fn, nm))
        if t == "field_expression":
            base = self.recv_type(m, fn, e.child_by_field_name("value"), depth + 1)
            return _type_name(self, _field_type(self, base, _t(e.child_by_field_name("field")))) if base else ""
        if t == "call_expression":
            f = e.child_by_field_name("function")
            if f is not None and f.type == "field_expression" and _t(f.child_by_field_name("field")) in \
                    ("ok_or_else", "ok_or", "unwrap", "expect", "clone", "as_ref", "context", "with_context", "map_err", "cloned", "as_deref"):
                return self.recv_type(m, fn, f.child_by_field_name("value"), depth + 1)
            hit = self.resolve_fn(m, fn, e) if depth < 10 else None
            if hit is not None:
                rt = _ret_type(hit[1])
                return _impl_type(hit[1]) if re.search(r"\bSelf\b", rt) else known(rt)
        return ""

    def resolve_fn(self, m: Mod, fn, call):
        """The repository function a call names: `self.f`/`Self::f` in the same impl type, `f` in the same file or imported,
        or a name defined once in the repository (or only by impls of one trait)."""
        f = call.child_by_field_name("function")
        if f is None:
            return None
        recv, name = "", _t(f)
        if f.type == "field_expression":
            recv, name = _t(f.child_by_field_name("value")), _t(f.child_by_field_name("field"))
        elif f.type == "scoped_identifier":
            recv, name = _t(f.child_by_field_name("path")), _t(f.child_by_field_name("name"))
        elif f.type == "generic_function":
            name = _t(f.child_by_field_name("function")).split("::")[-1]
        if not re.fullmatch(r"\w+", name or ""):
            return None
        cands = self.fn_index.get(name) or []
        if not cands:
            return None
        if recv in ("self", "Self") or recv == _impl_type(call):
            here = _impl_type(call)
            same = [c for c in cands if _impl_type(c[1]) == here and here]
            if same:
                return same[0]
        if not recv:
            same = [c for c in cands if c[0] is m and not _impl_type(c[1])]
            if same:
                return same[0]
            if name in m.uses:
                return next((c for c in cands if not _impl_type(c[1])), None)
        if recv and f.type == "scoped_identifier" and recv[:1].islower() and recv not in ("crate", "super", "self"):
            seg = recv.split("::")[-1]      # `review::parse(..)`: the function of module `review`
            same = [c for c in cands if not _impl_type(c[1]) and re.search(rf"(^|/){re.escape(seg)}(\.rs|/mod\.rs)$", c[0].rel)]
            if len(same) == 1:
                return same[0]
        if recv and recv[:1].isupper():
            same = [c for c in cands if _impl_type(c[1]) == recv.split("::")[-1]]
            if same:
                return same[0]
        if len(cands) == 1:
            return cands[0]
        if recv and f.type == "field_expression":
            ty = self.recv_type(m, fn, f.child_by_field_name("value"))
            same = [c for c in cands if ty and (_impl_type(c[1]) == ty or _impl_trait(c[1]) == ty)]
            if len({_impl_type(c[1]) for c in same}) == 1:
                return same[0]
        traits = {_impl_trait(c[1]) for c in cands}
        if len(traits) == 1 and "" not in traits and recv:
            return cands[0]
        return None


def _ret_type(fn) -> str:
    r = fn.child_by_field_name("return_type") if fn is not None else None
    return _t(r)


class Ctx:
    """Where an expression is read: its file, function, the position reached and the arguments bound to the function's
    parameters by a caller (a parameter -> (argument node, the caller's Ctx))."""

    def __init__(self, m: Mod, fn, at: int, binds: dict | None = None):
        self.m, self.fn, self.at, self.binds = m, fn, at, binds or {}


# Values: a JSON-like tree read from a json! token tree, a struct literal or a builder; leaves are expressions in a Ctx.
class JObj(dict):
    pass


class JArr(list):
    pass


class JExpr:
    def __init__(self, node, ctx: Ctx):
        self.node, self.ctx = node, ctx


class Reader:
    def __init__(self, repo: Repo):
        self.repo = repo
        self.used: set = set()          # (function start byte, parameter) read as a changing part
        self.seen_text: list[str] = []  # functions followed while reading (for cache_control)
        self.model_mode = False
        self.cap_mode = False

    # --- values -------------------------------------------------------------------------------------------------
    def json_tt(self, tt, ctx: Ctx):
        kids = [c for c in (tt.children[1:-1] if tt.child_count >= 2 else []) if c.type not in ("line_comment", "block_comment")]
        opener = _t(tt.children[0]) if tt.child_count else ""
        segs, cur = [], []
        for c in kids:
            if c.type == "," or _t(c) == ",":
                segs.append(cur)
                cur = []
            else:
                cur.append(c)
        if cur:
            segs.append(cur)
        if opener == "(" and len(kids) == 1 and kids[0].type == "token_tree":
            return self.json_tt(kids[0], ctx)
        if opener == "{":
            out = JObj()
            for s in segs:
                ci = next((i for i, c in enumerate(s) if _t(c) == ":"), None)
                if ci is None or ci == 0:
                    continue
                key = _unq(s[0]) if s[0].type in ("string_literal", "raw_string_literal") else None
                if key is None:
                    continue
                out[key] = self.json_val(s[ci + 1:], ctx)
            return out
        if opener == "[":
            return JArr(self.json_val(s, ctx) for s in segs if s)
        return self.json_val(kids, ctx)

    def json_val(self, toks, ctx: Ctx):
        if not toks:
            return JExpr(None, ctx)
        if len(toks) == 1 and toks[0].type == "token_tree" and _t(toks[0].children[0]) in ("{", "["):
            return self.json_tt(toks[0], ctx)
        node = self.repo.reparse(_span(toks))
        return self.to_j(node, ctx) if node is not None else JExpr(None, ctx)

    def to_j(self, n, ctx: Ctx, depth: int = 0):
        """An expression as a JSON-like value where it can be read (object, array), else a leaf."""
        if n is None or depth > 12:
            return JExpr(n, ctx)
        t = n.type
        if t in ("reference_expression", "parenthesized_expression", "try_expression", "await_expression", "unary_expression"):
            inner = n.child_by_field_name("value") or (n.named_children[-1] if n.named_children else None)
            return self.to_j(inner, ctx, depth + 1)
        if t == "macro_invocation":
            mac = _t(n.child_by_field_name("macro")).split("::")[-1]
            tt = next((c for c in n.children if c.type == "token_tree"), None)
            if mac == "json" and tt is not None:
                return self.json_tt(tt, ctx)
            if mac == "vec" and tt is not None:
                arr = self.repo.reparse("[" + _t(tt)[1:-1] + "]")
                return self.to_j(arr, ctx, depth + 1) if arr is not None else JExpr(n, ctx)
            return JExpr(n, ctx)
        if t == "array_expression":
            return JArr(self.to_j(c, ctx, depth + 1) for c in n.named_children if c.type not in ("line_comment", "block_comment", "attribute_item"))
        if t == "struct_expression":
            return self.struct_obj(n, ctx, depth)
        if t == "identifier":
            got = self.lookup(_t(n), ctx, n)
            if got is not None:
                node, c2 = got
                return self.to_j(node, c2, depth + 1)
            return JExpr(n, ctx)
        if t == "call_expression":
            f = n.child_by_field_name("function")
            args = [a for a in (n.child_by_field_name("arguments").named_children if n.child_by_field_name("arguments") else [])
                    if a.type not in ("line_comment", "block_comment")]
            fname = _t(f).split("::")[-1] if f is not None else ""
            if f is not None and f.type == "field_expression":
                meth = _t(f.child_by_field_name("field"))
                recv = f.child_by_field_name("value")
                if meth in UNWRAP or meth in ("to_vec",):
                    return self.to_j(recv, ctx, depth + 1)
                b = self.builder_obj(n, ctx)
                if b is not None:
                    return b
            if fname in ("Some", "Ok", "Array", "from", "Box", "Arc", "Rc", "new") and len(args) == 1 and \
                    re.search(r"^(Some|Ok|Value::Array|Value::from|serde_json::Value::Array|Box::new|Arc::new|Rc::new)$", _t(f)):
                return self.to_j(args[0], ctx, depth + 1)
            b = self.builder_obj(n, ctx)
            if b is not None:
                return b
            hit = self.repo.resolve_fn(ctx.m, ctx.fn, n) if depth < 8 else None
            if hit is not None:
                tail = _tail(hit[1])
                if tail is not None:
                    self.seen_text.append(_t(hit[1]))
                    return self.to_j(tail, self.bind(hit, n, ctx), depth + 1)
        return JExpr(n, ctx)

    def bind(self, hit, call, ctx: Ctx) -> Ctx:
        m, fn = hit
        an = call.child_by_field_name("arguments")
        args = [a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")]
        f = call.child_by_field_name("function")
        ps = _params(fn)
        if f is not None and f.type == "scoped_identifier" and _has_self(fn):
            args = args[1:]
        return Ctx(m, fn, fn.end_byte, {p: (a, ctx) for p, a in zip(ps, args)})

    def lookup(self, name: str, ctx: Ctx, at=None):
        """(value node, its Ctx) for a name: a bound parameter, a local `let` before the position, a const or static."""
        if name in ctx.binds:
            return ctx.binds[name]
        fn = ctx.fn
        if fn is not None:
            pos = at.start_byte if at is not None and _same_tree(at, ctx) else ctx.at
            best = None
            for x in self.repo.lets(ctx.m, fn):
                if x.end_byte <= pos:
                    pat = x.child_by_field_name("pattern")
                    if pat is not None and re.fullmatch(rf"(mut\s+)?{re.escape(name)}", _t(pat)) and x.child_by_field_name("value") is not None:
                        best = x
            if best is not None:
                return best.child_by_field_name("value"), Ctx(ctx.m, fn, best.start_byte, ctx.binds)
            if name in _params(fn):
                return None
        c = self.repo.const(ctx.m, name)
        if c is not None:
            return c[1], Ctx(c[0], None, 0)
        return None

    def struct_obj(self, n, ctx: Ctx, depth: int) -> JObj:
        tname = _t(n.child_by_field_name("name")).split("<")[0].split("::")[-1]
        renames, rename_all = _serde(self.repo, tname)
        out = JObj()
        body = n.child_by_field_name("body")
        for fi in (body.named_children if body is not None else []):
            if fi.type == "field_initializer":
                k, v = _t(fi.child_by_field_name("field")), fi.child_by_field_name("value")
            elif fi.type == "shorthand_field_initializer":
                k = _t(fi.named_children[0]) if fi.named_children else ""
                v = fi.named_children[0] if fi.named_children else None
            else:
                continue
            if v is not None and v.type == "identifier" and _t(v) == "None":
                continue
            key = renames.get(k) or (_camel(k) if rename_all == "camelCase" else k)
            out[key] = self.to_j(v, ctx, depth + 1)
        out.tname = tname
        return out

    def builder_obj(self, call, ctx: Ctx):
        """A builder chain (`X::default().model(..).max_tokens(..).build()`, `ChatMessage::system(x)`) as an object."""
        chain, head = [], call
        while head is not None and head.type == "call_expression":
            f = head.child_by_field_name("function")
            if f is None:
                break
            if f.type == "field_expression":
                an = head.child_by_field_name("arguments")
                chain.append((_t(f.child_by_field_name("field")), [a for a in (an.named_children if an is not None else [])
                                                                   if a.type not in ("line_comment", "block_comment")]))
                head = f.child_by_field_name("value")
                while head is not None and head.type in ("try_expression", "await_expression", "parenthesized_expression"):
                    head = head.named_children[0] if head.named_children else None
            else:
                an = head.child_by_field_name("arguments")
                chain.append((_t(f), [a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")]))
                head = None
                break
        if not chain:
            return None
        chain.reverse()
        first = chain[0][0]
        role = re.search(r"(System|User|Assistant|Developer)(Message|\b)|ChatMessage::(system|user|assistant)|Message::(system|user|assistant)", first)
        out = JObj()
        if role:
            out["role"] = JExpr(self.repo.reparse('"' + next(g for g in role.groups() if g and g not in ("Message",)).lower() + '"'), ctx)
            if len(chain[0][1]) == 1:
                out["content"] = self.to_j(chain[0][1][0], ctx)
        if head is not None and head.type == "identifier" and not role:
            base = self.lookup(_t(head), ctx, head)
            if base is not None and base[0] is not None and base[0].type == "call_expression":
                b = self.builder_obj(base[0], base[1])
                if isinstance(b, JObj):
                    out.update(b)
        for meth, args in chain[(0 if not role else 1):]:
            key = re.sub(r"^(with_|set_)", "", meth.split("::")[-1])
            if key in ("default", "new", "builder", "build", "into", "clone", "unwrap", "expect", "to_owned") and not args:
                continue
            if key == "agent" and args:
                out["model"] = self.to_j(args[0], ctx)
            elif key == "preamble" and args:
                out["system"] = self.to_j(args[0], ctx)
            elif key in ("content", "text") and args:
                out["content"] = self.to_j(args[0], ctx)
            elif key in ("messages",) and args:
                out["messages"] = self.to_j(args[0], ctx)
            elif key in ("message", "append_message", "push_message") and args:
                out.setdefault("messages", JArr())
                if isinstance(out["messages"], JArr):
                    out["messages"].append(self.to_j(args[0], ctx))
            elif key in ("from_system",) and args:
                out["system"] = self.to_j(args[0], ctx)
            elif key in ("from_user",) and args:
                out["messages"] = JArr([JObj(role=JExpr(self.repo.reparse('"user"'), ctx), content=self.to_j(args[0], ctx))])
            elif key == "new" and first.split("::")[0].endswith("ChatRequest") and args:
                out["messages"] = self.to_j(args[0], ctx)
            elif args:
                out[key] = self.to_j(args[0], ctx)
        out.tname = first.split("::")[0]
        return out if (role or set(out) & ({"model", "messages", "system"} | set(CAP_KEYS))) else None

    # --- text ---------------------------------------------------------------------------------------------------
    def text(self, j, depth: int = 0) -> list[P.Part]:
        if isinstance(j, JObj):
            out = P.lit("{")
            for k, v in j.items():
                out += P.lit(f'"{k}": ') + self.text(v, depth + 1) + P.lit(", ")
            return out + P.lit("}")
        if isinstance(j, JArr):
            out = P.lit("[")
            for v in j:
                out += self.text(v, depth + 1) + P.lit(", ")
            return out + P.lit("]")
        if isinstance(j, JExpr):
            return self.expr(j.node, j.ctx, depth)
        return P.unk("?")

    def expr(self, n, ctx: Ctx, depth: int = 0) -> list[P.Part]:
        where = ctx.m.where(n) if n is not None and _same_tree(n, ctx) else ctx.m.rel
        if n is None:
            return P.unk("?", where)
        if depth > 30:
            return P.unk(_t(n)[:80], where)
        t = n.type
        s = _unq(n)
        if s is not None:
            return P.lit(s, where)
        if t in ("integer_literal", "float_literal"):
            return P.lit(re.sub(r"_", "", re.sub(r"_?(u|i|f)(8|16|32|64|128|size)$", "", _t(n))), where)
        if t == "boolean_literal":
            return P.lit(_t(n), where)
        if t in ("reference_expression", "parenthesized_expression", "try_expression", "await_expression", "unary_expression", "type_cast_expression"):
            inner = n.child_by_field_name("value") or (n.named_children[0] if n.named_children else None)
            return self.expr(inner, ctx, depth + 1)
        if t == "macro_invocation":
            return self.macro(n, ctx, depth)
        if t in ("identifier", "scoped_identifier"):
            name = _t(n).split("::")[-1]
            if t == "identifier" and name in ctx.binds:
                node, c2 = ctx.binds[name]
                return self.expr(node, c2, depth + 1)
            got = self.lookup(name, ctx, n) if t == "identifier" or name.isupper() else None
            if got is not None:
                return self.expr(got[0], got[1], depth + 1)
            if t == "identifier" and ctx.fn is not None and name in _params(ctx.fn):
                self.used.add((ctx.fn.start_byte, ctx.m.rel, name))
                if self.model_mode:
                    d = self.typed_default(ctx, [name], _param_type(ctx.fn, name))
                    if d:
                        return P.lit(d, where)
                return P.var(name, where)
            return P.unk(_t(n), where)
        if t == "field_expression":
            if self.model_mode or self.cap_mode:
                d = self.field_default(n, ctx, "model" if self.model_mode else "int")
                if d:
                    return P.lit(d, where)
            root = _t(n).split(".")[0]
            if ctx.fn is not None and root in _params(ctx.fn):
                self.used.add((ctx.fn.start_byte, ctx.m.rel, root))
            if root in ctx.binds:
                node, c2 = ctx.binds[root]
                return P.var(_t(n), where) + ([] if True else self.expr(node, c2))
            return P.var(_t(n), where)
        if t == "binary_expression" and _t(n.child_by_field_name("operator")) == "+":
            return self.expr(n.child_by_field_name("left"), ctx, depth + 1) + self.expr(n.child_by_field_name("right"), ctx, depth + 1)
        if t == "call_expression":
            f = n.child_by_field_name("function")
            an = n.child_by_field_name("arguments")
            args = [a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")]
            if f is not None and f.type == "field_expression":
                meth = _t(f.child_by_field_name("field"))
                recv = f.child_by_field_name("value")
                if meth in UNWRAP:
                    return self.expr(recv, ctx, depth + 1)
                if meth in ("unwrap_or", "unwrap_or_else") and args and self.model_mode:
                    a = args[0]
                    if a.type == "closure_expression":
                        a = a.child_by_field_name("body")
                    got = self.expr(a, ctx, depth + 1)
                    if P.static(got):
                        return got
                    return self.expr(recv, ctx, depth + 1)
            if f is not None and re.search(r"^(Some|Ok|String::from|Cow::from|Cow::Borrowed|Box::new|Arc::new)$", _t(f)) and len(args) == 1:
                return self.expr(args[0], ctx, depth + 1)
            if self.model_mode:
                lits = [x for x in _walk(n) if x.type in ("string_literal", "raw_string_literal") and MODEL_LIKE.match(_unq(x) or "")]
                if lits and re.search(r"(?i)env|var|default|config|or_", _t(f)):
                    return P.lit(_unq(lits[-1]) or "", where)
            hit = self.repo.resolve_fn(ctx.m, ctx.fn, n) if depth < 20 else None
            if hit is not None:
                tail = _tail(hit[1])
                if tail is not None:
                    self.seen_text.append(_t(hit[1]))
                    return self.expr(tail, self.bind(hit, n, ctx), depth + 1)
            j = self.to_j(n, ctx)
            if not isinstance(j, JExpr):
                return self.text(j, depth + 1)
        if t == "struct_expression" or t == "array_expression":
            return self.text(self.to_j(n, ctx), depth + 1)
        return P.var(_t(n)[:120], where)

    def macro(self, n, ctx: Ctx, depth: int) -> list[P.Part]:
        where = ctx.m.where(n) if _same_tree(n, ctx) else ctx.m.rel
        mac = _t(n.child_by_field_name("macro")).split("::")[-1]
        tt = next((c for c in n.children if c.type == "token_tree"), None)
        if tt is None:
            return P.unk(_t(n)[:80], where)
        if mac in ("json", "vec"):
            return self.text(self.to_j(n, ctx), depth + 1)
        kids = tt.children[1:-1]
        args, cur = [], []
        for c in kids:
            if _t(c) == "," and c.type != "token_tree":
                args.append(cur)
                cur = []
            else:
                cur.append(c)
        if cur:
            args.append(cur)
        if mac == "include_str" and args and len(args[0]) == 1:
            rel = _unq(args[0][0])
            if rel:
                p = (self.repo.root / ctx.m.rel).parent / rel
                txt = read_text(p) if p.is_file() else ""
                return P.lit(txt, where) if txt else P.same(f"include_str!({rel})", where)
        if mac == "concat":
            out = []
            for a in args:
                out += self.json_text(a, ctx, depth)
            return out
        if mac in ("format", "formatdoc", "indoc", "format_args", "write", "writeln") and args:
            if mac in ("write", "writeln"):
                args = args[1:]
            fmt = _unq(args[0][0]) if len(args[0]) == 1 else None
            if fmt is None:
                return P.var(_t(n)[:120], where)
            if mac in ("formatdoc", "indoc"):
                fmt = _dedent(fmt)
            pos, named = [], {}
            for a in args[1:]:
                if len(a) >= 3 and a[0].type == "identifier" and _t(a[1]) == "=":
                    named[_t(a[0])] = a[2:]
                else:
                    pos.append(a)
            if mac == "indoc":
                return P.lit(fmt, where)
            out, k = [], 0
            last = 0
            for m in re.finditer(r"\{\{|\}\}|\{([^{}:]*)(?::[^{}]*)?\}", fmt):
                out += P.lit(fmt[last:m.start()], where)
                last = m.end()
                g = m.group(0)
                if g in ("{{", "}}"):
                    out += P.lit(g[0], where)
                    continue
                name = (m.group(1) or "").strip()
                if not name:
                    toks = pos[k] if k < len(pos) else None
                    k += 1
                elif name.isdigit():
                    toks = pos[int(name)] if int(name) < len(pos) else None
                else:
                    toks = named.get(name)
                    if toks is None:
                        out += self.expr(self.repo.reparse(name), ctx, depth + 1)
                        continue
                out += self.json_text(toks, ctx, depth) if toks else P.unk(g, where)
            return out + P.lit(fmt[last:], where)
        return P.var(_t(n)[:120], where)

    def json_text(self, toks, ctx, depth) -> list[P.Part]:
        if not toks:
            return []
        node = self.repo.reparse(_span(toks))
        return self.expr(node, ctx, depth + 1)

    # --- a configured model's default ---------------------------------------------------------------------------
    def field_default(self, n, ctx: Ctx, want: str = "model") -> str:
        """The code's default for a configured value read as a field (`self.config.model`, `params.max_tokens`): the
        initialiser a struct literal of that type gives the field, or its `#[serde(default = "f")]` function's value."""
        chain = _t(n).replace(" ", "").replace("\n", "").split(".")
        if not all(re.fullmatch(r"\w+", c) for c in chain):
            return ""
        if chain[0] == "self":
            ty = _impl_type(ctx.fn) if ctx.fn is not None else ""
        elif ctx.fn is not None and chain[0] in _params(ctx.fn):
            ty = _param_type(ctx.fn, chain[0])
        else:
            ty = ""
        return self.typed_default(ctx, chain[1:], ty, want) or (self.const_default(ctx, chain[-1]) if want == "model" else "")

    def typed_default(self, ctx: Ctx, path: list[str], ty: str, want: str = "model") -> str:
        t = _type_name(self.repo, ty)
        for i, f in enumerate(path):
            if not t:
                return ""
            if i == len(path) - 1:
                return self.init_default(t, f, want)
            t = _type_name(self.repo, _field_type(self.repo, t, f))
        return ""

    def init_default(self, tname: str, field: str, want: str = "model") -> str:
        for m, se in self.repo.inits.get(tname, []):
            body = se.child_by_field_name("body")
            for fi in (body.named_children if body is not None else []):
                if fi.type == "field_initializer" and _t(fi.child_by_field_name("field")) == field:
                    v = fi.child_by_field_name("value")
                    got = _pick(v, want)
                    if got:
                        return got
                    c = self.repo.const(m, _t(v).split("::")[-1].split(".")[0]) if re.fullmatch(r"[\w:]+(\.\w+\(\))*", _t(v)) else None
                    got = _pick(c[1], want) if c is not None else ""
                    if got:
                        return got
        for m, st in self.repo.structs.get(tname, []):      # #[serde(default = "f")] on the field
            for fd in _walk(st):
                if fd.type == "field_declaration" and _t(fd.child_by_field_name("name")) == field:
                    p, attrs = fd.prev_named_sibling, ""
                    while p is not None and p.type == "attribute_item":
                        attrs += _t(p)
                        p = p.prev_named_sibling
                    mm = re.search(r'default\s*=\s*"([\w:]+)"', attrs)
                    if mm:
                        fns = self.repo.fn_index.get(mm.group(1).split("::")[-1]) or []
                        same = [f for f in fns if f[0] is m] or fns
                        for _, fn in same[:1]:
                            got = _pick(_tail(fn), want)
                            if got:
                                return got
        return ""

    def const_default(self, ctx: Ctx, field: str) -> str:
        """A configured model with no initialiser read: a `*MODEL*` const the function names, else the file's only one."""
        if not re.search(r"(?i)model", field):
            return ""
        names = set(re.findall(r"\b([A-Z][A-Z0-9_]*MODEL[A-Z0-9_]*)\b", _t(ctx.fn) if ctx.fn is not None else ""))
        if not names:
            names = {k for k in ctx.m.consts if "MODEL" in k}
        vals = set()
        for nm in names:
            got = self.repo.const(ctx.m, nm)
            s = _unq(got[1]) if got is not None else None
            if s and MODEL_LIKE.match(s):
                vals.add(s)
        return next(iter(vals)) if len(vals) == 1 else ""


def _span(toks) -> str:
    """The source text of sibling tokens (of a file's tree or a reparsed value alike)."""
    p = toks[0].parent
    if p is None:
        return " ".join(_t(x) for x in toks)
    return p.text[toks[0].start_byte - p.start_byte:toks[-1].end_byte - p.start_byte].decode("utf-8", "replace")


def _pick(v, want: str) -> str:
    """A model name (`want` "model": the last model-like string literal) or a whole number ("int") written in a value."""
    if v is None:
        return ""
    if want == "int":
        nums = [re.sub(r"_", "", re.sub(r"(u|i)(8|16|32|64|128|size)$", "", _t(x))) for x in _walk(v) if x.type == "integer_literal"]
        return nums[0] if len(nums) == 1 and nums[0].isdigit() else ""
    lits = [_unq(x) for x in _walk(v) if x.type in ("string_literal", "raw_string_literal")]
    lits = [x for x in lits if x and MODEL_LIKE.match(x)]
    return lits[-1] if lits else ""


def _same_tree(n, ctx: Ctx) -> bool:
    """A node of the file's own tree (not a reparsed value): its bytes are the file's."""
    try:
        return ctx.m.b[n.start_byte:n.end_byte] == n.text
    except Exception:       # noqa: BLE001
        return False


def _has_self(fn) -> bool:
    ps = fn.child_by_field_name("parameters")
    return ps is not None and any(p.type == "self_parameter" for p in ps.named_children)


def _tail(fn):
    """The value a function returns: its block's tail expression, or a lone `return x`."""
    body = fn.child_by_field_name("body") if fn is not None else None
    if body is None:
        return None
    kids = [c for c in body.named_children if c.type not in ("line_comment", "block_comment")]
    if kids and not re.search(r"_statement$|_declaration$|_item$|^attribute", kids[-1].type) and body.children[-2] == kids[-1]:
        return kids[-1]
    if kids and kids[-1].type == "expression_statement" and body.children[-2] == kids[-1] and kids[-1].named_children and \
            kids[-1].named_children[0].type in ("match_expression", "if_expression", "block") and not _t(kids[-1]).rstrip().endswith(";"):
        return kids[-1].named_children[0]       # a trailing `match` / `if` is the function's value
    rets = [x for x in _walk(body) if x.type == "return_expression" and _fn_of(x) == fn]
    if len(rets) == 1 and rets[0].named_children:
        return rets[0].named_children[0]
    if kids and kids[-1].type == "expression_statement" and kids[-1].named_children and kids[-1].named_children[0].type == "return_expression":
        r = kids[-1].named_children[0]
        return r.named_children[0] if r.named_children else None
    return None


def _camel(s: str) -> str:
    head, *rest = s.split("_")
    return head + "".join(x[:1].upper() + x[1:] for x in rest)


def _dedent(s: str) -> str:
    lines = s.split("\n")
    ind = min((len(x) - len(x.lstrip()) for x in lines if x.strip()), default=0)
    return "\n".join(x[ind:] for x in lines).strip("\n")


def _serde(repo: Repo, tname: str):
    for m, st in repo.structs.get(tname, [])[:1]:
        attrs, p = "", st.prev_named_sibling
        while p is not None and p.type == "attribute_item":
            attrs += _t(p)
            p = p.prev_named_sibling
        ra = re.search(r'rename_all\s*=\s*"(\w+)"', attrs)
        ren = {}
        for fd in _walk(st):
            if fd.type == "field_declaration":
                q, fa = fd.prev_named_sibling, ""
                while q is not None and q.type == "attribute_item":
                    fa += _t(q)
                    q = q.prev_named_sibling
                mm = re.search(r'rename\s*=\s*"([^"]+)"', fa)
                if mm:
                    ren[_t(fd.child_by_field_name("name"))] = mm.group(1)
        return ren, (ra.group(1) if ra else "")
    return {}, ""


def _type_name(repo: Repo, ty: str) -> str:
    for nm in reversed(re.findall(r"\b([A-Z]\w*)\b", ty or "")):
        if nm in repo.structs or nm in repo.inits:
            return nm
    return ""


def _field_type(repo: Repo, tname: str, field: str) -> str:
    for m, st in repo.structs.get(tname, []):
        for fd in _walk(st):
            if fd.type == "field_declaration" and _t(fd.child_by_field_name("name")) == field:
                return _t(fd.child_by_field_name("type"))
    return ""


# --- a request's parts -------------------------------------------------------------------------------------------------

def _get(j, *keys):
    for k in keys:
        if isinstance(j, JObj) and k in j:
            return j[k]
    return None


def _shape(o: JObj) -> bool:
    keys = set(o)
    if "model" in keys and keys & SHAPE_KEYS:
        return True
    if keys & set(CAP_KEYS) and keys & {"messages", "contents", "input", "prompt"}:
        return True
    return "contents" in keys and bool(keys & {"generationConfig", "generation_config", "systemInstruction", "system_instruction",
                                              "tool_config", "toolConfig", "safetySettings", "safety_settings"})


def _messages(rd: Reader, j) -> list[P.Message]:
    out = []
    if isinstance(j, JArr):
        for e in j:
            if isinstance(e, JObj) and ("role" in e or "content" in e or "parts" in e):
                role = P.text_of(rd.text(e["role"])) if "role" in e else "user"
                role = {"model": "assistant"}.get(role, role) or "user"
                c = e.get("content", e.get("parts"))
                out.append(P.Message(role if role in ("system", "developer", "user", "assistant", "tool") else "user", _blocks(rd, c)))
            else:
                out.append(P.Message("history", rd.text(e)))
    elif j is not None:
        out.append(P.Message("history", rd.text(j)))
    return out


def _blocks(rd: Reader, c) -> list[P.Part]:
    if isinstance(c, JArr):
        parts = []
        for b in c:
            parts += rd.text(b["text"]) if isinstance(b, JObj) and "text" in b else rd.text(b)
        return parts
    if isinstance(c, JObj) and "parts" in c:
        return _blocks(rd, c["parts"])
    if isinstance(c, JObj) and "text" in c:
        return rd.text(c["text"])
    return rd.text(c) if c is not None else []


def _has_key(j, key: str, depth: int = 0) -> bool:
    if depth > 12:
        return False
    if isinstance(j, JObj):
        return key in j or any(_has_key(v, key, depth + 1) for v in j.values())
    if isinstance(j, JArr):
        return any(_has_key(v, key, depth + 1) for v in j)
    return False


def read_request(rd: Reader, o: JObj, api_hint: str = "") -> dict:
    fields = JObj(o)
    for sub in ("generationConfig", "generation_config", "options", "config", "output_config", "parameters"):
        if isinstance(fields.get(sub), JObj):
            for k, v in fields[sub].items():
                fields.setdefault(k, v)
    keys = set(fields)
    api = api_hint
    if not api:
        if "contents" in keys:
            api = "gemini"
        elif "system" in keys or "anthropic_version" in keys or ("thinking" in keys and "messages" in keys):
            api = "anthropic"
        elif "input" in keys and "messages" not in keys:
            api = "openai_responses"
        else:
            api = "openai_chat"
    msgs: list[P.Message] = []
    tools = _get(fields, "tools", "functions")
    if tools is not None:
        msgs.append(P.Message("tools", rd.text(tools)))
    if api == "gemini":
        si = _get(fields, "systemInstruction", "system_instruction")
        if si is not None:
            msgs.append(P.Message("system", _blocks(rd, si)))
        msgs += _messages(rd, fields.get("contents"))
    else:
        if "system" in fields:
            msgs.append(P.Message("system", _blocks(rd, fields["system"])))
        if "instructions" in fields:
            msgs.append(P.Message("system", rd.text(fields["instructions"])))
        if "messages" in fields:
            msgs += _messages(rd, fields["messages"])
        if "input" in fields:
            msgs += _messages(rd, fields["input"]) if isinstance(fields["input"], JArr) else [P.Message("user", rd.text(fields["input"]))]
        if "prompt" in fields:
            msgs.append(P.Message("user", rd.text(fields["prompt"])))
    model = ""
    before = set(rd.used)
    if "model" in fields:
        rd.model_mode = True
        try:
            mp = rd.text(fields["model"])
        finally:
            rd.model_mode = False
        model = P.text_of(mp) if mp and P.static(mp) else ""
    cap_key = next((k for k in CAP_KEYS if k in fields), "")
    cap = None
    if cap_key:
        rd.cap_mode = True
        try:
            cp = rd.text(fields[cap_key])
        finally:
            rd.cap_mode = False
        cv = P.text_of(cp).strip()
        cap = int(cv) if cv.isdigit() and P.static(cp) else None
    rd.knobs = set(rd.used) - before
    struct = [k for k in STRUCT_KEYS if k in fields and not (k == "tool_choice" and _choice_free(rd, fields[k]))]
    tkeys = [k for k in THINK_KEYS if k in fields]
    if "effort" in fields and isinstance(o.get("output_config"), JObj):
        tkeys.append("effort")
    thinking = [k for k in tkeys if not THINK_OFF.search(P.text_of(rd.text(fields[k])).strip() or _leaf(fields[k]))]
    stream = "stream" in fields and P.text_of(rd.text(fields["stream"])) == "true"
    return {"api": api, "msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key), "structured": struct,
            "stream": stream, "thinking": thinking, "thinking_off": bool(tkeys) and not thinking, "schema": None,
            "cache_control": _has_key(o, "cache_control") or any("cache_control" in t for t in rd.seen_text)}


def _follow(rd: Reader, req: dict, m: Mod, fn) -> set:
    """The function's parameters the request's head (tools, system), conversation, model or limit is read from: a caller
    that supplies them is where the request is judged. A parameter only in the user message is the per-call input."""
    ps = set(_params(fn))
    out = {x[2] for x in getattr(rd, "knobs", set()) if (x[0], x[1]) == (fn.start_byte, m.rel)}
    for msg in req["msgs"]:
        if msg.head or msg.role == "history":
            for p in msg.parts:
                root = re.split(r"[.\[(]", p.text, 1)[0]
                if p.kind == P.VAR and p.where.split(":")[0] == m.rel and root in ps:
                    out.add(root)
    return out


def _leaf(j) -> str:
    return _t(j.node) if isinstance(j, JExpr) and j.node is not None else ""


# --- where the reply goes ----------------------------------------------------------------------------------------------

def _stmt(text: str, i: int) -> str:
    a = max(text.rfind(";", 0, i), text.rfind("{", 0, i), text.rfind("}", 0, i)) + 1
    b = min([x for x in (text.find(";", i), text.find("{", i)) if x >= 0] or [len(text)])
    return text[a:b]


def finish_checked(body: str, depth: int = 0, rx=FINISH) -> bool:
    """Why the reply stopped is compared or matched (not only stored or logged), unless only with reasons other than the
    limit (a refusal, a tool call, a filter). Read by line: a method chain over several lines is one statement."""
    lines = body.split("\n")
    starts, pos = [], 0
    for ln in lines:
        starts.append(pos)
        pos += len(ln) + 1
    for h in rx.finditer(body):
        i = max(k for k, st in enumerate(starts) if st <= h.start())
        j = i
        while j > 0 and lines[j].lstrip().startswith("."):
            j -= 1
        stmt = " ".join(x.strip() for x in lines[j:i + 1])
        k = i
        while k + 1 < len(lines) and lines[k + 1].lstrip().startswith("."):
            k += 1
            stmt += " " + lines[k].strip()
        if re.match(r"\s*(match\b|.*\bmatch\s)", stmt) and not re.search(r"==|!=|matches!", stmt):
            arms = " ".join(lines[i:i + 10])
            if CUT_STOP.search(arms) and not _tool_only(body, h.start()):
                return True
            continue
        if re.search(r"==|!=|matches!|^\s*(if|while|else\s+if)\b|\bif\s+let\b", stmt):
            if OTHER_STOP.search(stmt) and not CUT_STOP.search(stmt):
                continue
            if _tool_only(body, h.start()):
                continue        # checked only when the reply is a tool call: a text reply cut at the limit is not
            return True
        kept = re.match(r"\s*let\s+(?:mut\s+)?(\w+)\s*(?::[^=]+)?=", stmt)
        if kept and depth < 2 and finish_checked(body[h.end():], depth + 1, re.compile(rf"\b{kept.group(1)}\b")):
            return True
    return False


TOOL_COND = re.compile(r"(?i)tool_?calls?|tool_?use|function_?calls?")
EARLY_TEXT = re.compile(r"\bif\s+!\s*[\w.]+(?:\.trim\(\))?\.is_empty\(\)\s*\{[^{}]*?(?:\{[^{}]*\}[^{}]*?)*\breturn\s+Ok\(")


def _tool_only(body: str, at: int) -> bool:
    """The stop-reason check at `at` sits in a branch taken only for a tool call (`if has_tool_calls { if finish ==
    "length" {..} }`), or its own condition also asks for a tool block (`stop == "max_tokens" && content has tool_use`)."""
    end = body.find("{", at)
    # a tool block asked for beside the stop check (`&& has_tool_use`); a stop value named in a string (`"tool_calls" |
    # "stop"`, an allow-list of finish reasons) is the check itself, not a tool condition
    cond = body[at:end] if end != -1 else ""
    if "&&" in cond and TOOL_COND.search(cond.split("&&", 1)[1]) and end - at < 600:
        return True
    if EARLY_TEXT.search(body[:at]):
        return True         # reached only when the reply has no text: a text reply cut at the limit was returned before it
    depth, i = 0, at
    while i > 0:
        i -= 1
        ch = body[i]
        if ch == "}":
            depth += 1
        elif ch == "{":
            if depth == 0:
                head = re.sub(r"//[^\n]*", "", body[max(body.rfind(";", 0, i), body.rfind("}", 0, i), body.rfind("{", 0, i)) + 1:i])
                if re.match(r"\s*(else\s+)?if\b", head) and TOOL_COND.search(head):
                    return True
                if re.match(r"\s*(fn|impl)\b|.*\bfn\s", head):
                    return False
            else:
                depth -= 1
    return False


def _parse_kind(text: str, at: int) -> str:
    """'default' when the parse at `at` (or, at 0 in a helper, every parse in it) goes on with a fallback, else 'fails'."""
    spots = [p.start() for p in PARSE.finditer(text)] if at == 0 else [at]
    for a in spots:
        st = _stmt(text, a) + text[a:a + 160].split(";")[0]
        if not re.search(r"\.ok\(\)|unwrap_or|if\s+let\s+Ok\(|\bmatch\b|Err\(_?\w*\)\s*=>\s*(?!return\b|Err\b|\{?\s*return\b|bail|anyhow)", st):
            return "fails"
    return "default" if spots else "fails"


def _bound_from(fn, anchor) -> set:
    """Names `let`-bound from the anchor's value in `fn`, then from those names (not through a parse)."""
    names: set = set()
    for x in _walk(fn) if fn is not None else []:
        if x.type == "let_declaration" and x.end_byte >= anchor.end_byte:
            v = x.child_by_field_name("value")
            if v is None:
                continue
            if (v.start_byte <= anchor.start_byte and anchor.end_byte <= v.end_byte) or \
                    (names and re.search(r"\b(" + "|".join(map(re.escape, names)) + r")\b", _t(v)) and not PARSE.search(_t(v))):
                names |= {_t(i) for i in _walk(x.child_by_field_name("pattern")) if i.type == "identifier"}
    return names


def _returns(fn, anchor) -> bool:
    """The function hands the reply back as it came (the response, its text, or the text with its stats): the anchor is in
    its tail or a `return`, or a name bound from it is, and what is returned is not a struct literal of its own."""
    if fn is None:
        return False
    names = set()
    for x in _walk(fn):
        if x.type == "let_declaration" and x.end_byte >= anchor.end_byte:
            v = x.child_by_field_name("value")
            if v is None:
                continue
            if (v.start_byte <= anchor.start_byte and anchor.end_byte <= v.end_byte) or \
                    (names and re.search(r"\b(" + "|".join(map(re.escape, names)) + r")\b", _t(v)) and not PARSE.search(_t(v))):
                names |= {_t(i) for i in _walk(x.child_by_field_name("pattern")) if i.type == "identifier"}
    tail = _tail(fn)
    outs = [tail] if tail is not None else []
    outs += [r for r in _walk(fn) if r.type == "return_expression" and _fn_of(r) == fn]
    for o in outs:
        if o.start_byte <= anchor.start_byte and anchor.end_byte <= o.end_byte:
            return not PARSE.search(_t(o))
        if names and re.search(r"\b(" + "|".join(map(re.escape, names)) + r")\b", _t(o)):
            inner = o
            while inner is not None and inner.type in ("call_expression", "return_expression", "try_expression") and \
                    re.match(r"^(return\s+)?(Ok|Some)\(", _t(inner)):
                an = inner.child_by_field_name("arguments") if inner.type == "call_expression" else None
                inner = (an.named_children[0] if an is not None and an.named_children else
                         inner.named_children[0] if inner.type == "return_expression" and inner.named_children else None)
            if inner is not None and inner.type == "struct_expression":
                continue
            if not PARSE.search(_t(o)):
                return True
    return False


def _other_branches(fn, anchor) -> list[tuple[int, int]]:
    """Byte ranges of the branches that do not run when the anchor's does: the other arms of each `match` around it, and the
    `else` of an `if` whose branch holds it (a request in one arm is not followed by its sibling arms' calls), and the
    branch an `if` takes on an HTTP error status after it (it parses the error body, not the reply)."""
    out = []
    for a in _ancestors(anchor):
        if fn is not None and a == fn:
            break
        p = a.parent
        if p is None:
            break
        if a.type == "match_arm" and p.type == "match_block":
            out += [(c.start_byte, c.end_byte) for c in p.named_children if c.type == "match_arm" and c != a]
        elif p.type == "if_expression" and a == p.child_by_field_name("consequence"):
            alt = p.child_by_field_name("alternative")
            if alt is not None:
                out.append((alt.start_byte, alt.end_byte))
    for x in _walk(fn) if fn is not None else []:
        if x.type == "if_expression" and x.start_byte >= anchor.end_byte:
            cond, cons = x.child_by_field_name("condition"), x.child_by_field_name("consequence")
            if cond is not None and cons is not None and ERR_STATUS.search(_t(cond)):
                out.append((cons.start_byte, cons.end_byte))
    return out


def _blank(b: bytes, base: int, ranges: list[tuple[int, int]]) -> bytes:
    """`b` (which starts at byte `base`) with the ranges replaced by spaces, newlines kept, so offsets and lines still hold."""
    if not ranges:
        return b
    x = bytearray(b)
    for s, e in ranges:
        for i in range(max(s - base, 0), min(e - base, len(x))):
            if x[i] != 10:
                x[i] = 32
    return bytes(x)


def _callee_checks(repo: Repo, m: Mod, fn) -> bool:
    """A function the reply is handed to that hands it on to one that checks why it stopped (`finish` -> `parse`)."""
    for c in _walk(fn):
        if c.type == "call_expression" and c.child_by_field_name("arguments") is not None:
            hit = repo.resolve_fn(m, fn, c)
            if hit is not None and hit[1] != fn and finish_checked(_t(hit[1])):
                return True
    return False


def _local_usage(repo: Repo, m: Mod, fn, anchor, reply_is_text: bool) -> dict:
    body = _t(fn) if fn is not None else ""
    skip = _other_branches(fn, anchor)
    after = _blank(m.b[anchor.end_byte:(fn.end_byte if fn is not None else len(m.b))], anchor.end_byte, skip).decode("utf-8", "replace")
    tu = TEXT_USE.search(after)
    from_ = 0 if reply_is_text else (tu.start() if tu else len(after))
    on_cut = ""
    checked = finish_checked(body)
    spots = [p.start() for p in PARSE.finditer(after)]
    helpers: dict = {}
    helper_text: dict = {}
    for c in (_walk(fn) if fn is not None else []):     # a repository function handed the reply that parses it or checks why it stopped
        if c.type != "call_expression" or c.start_byte < anchor.end_byte or any(a <= c.start_byte < b for a, b in skip) \
                or not c.child_by_field_name("arguments") \
                or not c.child_by_field_name("arguments").named_children:
            continue
        hit = repo.resolve_fn(m, fn, c)
        if hit is None or hit[1] == fn:
            continue
        ht = _t(hit[1])
        if finish_checked(ht) or _callee_checks(repo, hit[0], hit[1]):
            checked = True
        if PARSE.search(ht) and (reply_is_text or TEXT_USE.search(ht)):
            at = c.start_byte - anchor.end_byte
            # a helper that falls back on its own (`match from_str(..) { Err(_) => default }`) is a default however it is called
            helpers[at] = _parse_kind(ht, 0)
            helper_text[at] = ht
            from_ = min(from_, at)
    for at in sorted(set(spots) | set(helpers)):
        if at < from_:
            continue
        kind = helpers.get(at) if helpers.get(at) == "default" else _parse_kind(after, at)
        if kind == "default":
            on_cut = on_cut or "default"
        else:
            on_cut = "fails"
            break
    js = None
    head = m.b[(fn.start_byte if fn is not None else 0):anchor.end_byte].decode("utf-8", "replace")
    for at in sorted({p.start() for p in JSON_PARSE.finditer(after)} | {a for a in helpers if JSON_PARSE.search(helper_text.get(a, ""))}):
        if at < from_:
            continue
        open_ = after.find("(", at)
        arg = _balanced(after, open_) if open_ >= 0 else ""
        callee = after[at:open_] if open_ >= 0 else ""
        js = J.info(m.rel, anchor.end_point[0] + 1 + after[:at].count("\n"), arg, head + after[:at], "", callee)
        if js is not None:
            # a caller handed the reply's text (not the body), and a JSON parse reads it (or a repository helper that parses
            # and sends nothing itself): the call itself or a name bound from it
            names = _bound_from(fn, anchor)
            parses = bool(JSON_PARSE.search(callee)) or (at in helper_text and not re.search(r"\.send\s*\(", helper_text[at]))
            js["text_taken"] = reply_is_text and parses and (_t(anchor) in arg or bool(names and re.search(r"\b(" + "|".join(map(re.escape, names)) + r")\b", arg)))
            break
    return {"finish_checked": checked, "text_used": bool(tu) or reply_is_text, "parsed": bool(on_cut), "on_cut": on_cut,
            "returns": _returns(fn, anchor), "json": js}


JSON_PARSE = re.compile(r"serde_json::from_(?:str|slice)\b|\bjson5::from_str|\bfrom_str::<")


def _balanced(text: str, open_: int) -> str:
    """The text inside the parentheses that open at `open_` (at most 300 characters)."""
    depth = 0
    for i in range(open_, min(len(text), open_ + 300)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth == 0:
            return text[open_ + 1:i]
    return text[open_ + 1:open_ + 300]


def _trait_hint(repo: Repo, m: Mod, call) -> str:
    """The trait a method call's receiver is declared as, when the reader can tell (`Box<dyn T>`, `&dyn T`, `impl T`)."""
    f = call.child_by_field_name("function")
    fn = _fn_of(call)
    if f is None or f.type != "field_expression" or fn is None:
        return ""
    return repo.recv_type(m, fn, f.child_by_field_name("value"))


def _callers(repo: Repo, m: Mod, fn) -> list:
    """(file, function, call) for each call of this function the reader can tie to it."""
    name = _t(fn.child_by_field_name("name"))
    out = []
    for om, c in repo.calls_named(name):
        if True:
            if om.in_test(c):
                continue
            hit = repo.resolve_fn(om, _fn_of(c), c)
            # a trait method called through the trait (`self.client.completions(..)`, `Box<dyn LlmClient>`) may reach any impl
            same = hit is not None and (hit[1] == fn or (bool(_impl_trait(fn)) and _impl_trait(hit[1]) == _impl_trait(fn)
                                                         and _trait_hint(repo, om, c) == _impl_trait(fn)))
            an = c.child_by_field_name("arguments")
            n_args = len([a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")])
            if n_args != len(_params(fn)) and not (c.child_by_field_name("function").type == "scoped_identifier" and _has_self(fn)):
                continue        # not this function: a method of the same name with another arity
            if same and _fn_of(c) is not None and _fn_of(c) != fn:
                out.append((om, _fn_of(c), c))
    return out


# --- discovery ---------------------------------------------------------------------------------------------------------

# rig (rig-core): an agent or completion model built with `client.agent(model).preamble(..).max_tokens(..).build()` and sent
# with a trait method. The send needs its trait in scope, so a call of one of these names in a file that imports it from rig
# is a request, in code or inside a macro body (`with_agent!(self, agent, agent.prompt(p).await)`).
RIG_USE = re.compile(r"\buse\s+rig(?:_core)?::")
RIG_SENDS = {"prompt": "Prompt", "prompt_typed": "TypedPrompt", "stream_prompt": "StreamingPrompt", "chat": "Chat",
             "stream_chat": "StreamingChat", "extract": "extractor"}
RIG_STRUCTURED = ("prompt_typed", "extract")
RIG_STREAM = ("stream_prompt", "stream_chat")


def _rig_sends(src: str) -> set[str]:
    """The rig send methods whose trait the file brings in (`use rig::completion::{Prompt, TypedPrompt}`, a prelude glob)."""
    if not RIG_USE.search(src):
        return set()
    uses = " ".join(m.group(0) for m in re.finditer(r"\buse\s+rig(?:_core)?::[^;]*;", src))
    glob = re.search(r"rig(?:_core)?::(?:prelude|completion|streaming)::\*", uses)
    out = {k for k, tr in RIG_SENDS.items() if glob or re.search(rf"\b{tr}\b", uses)}
    if "extract" in out or re.search(r"\.extractor\s*(?:::<[^>]*>)?\s*\(", src):
        out.add("extract") if re.search(r"\.extractor\s*(?:::<[^>]*>)?\s*\(", src) else out.discard("extract")
    return out


def _tok_args(ident):
    """The `( .. )` token tree right after a method name inside a macro body."""
    nx = ident.next_sibling
    if nx is not None and nx.type == "::":       # `prompt_typed::<T>(..)`
        while nx is not None and nx.type != "token_tree":
            nx = nx.next_sibling
    while nx is not None and nx.type == "token_tree" and not _t(nx).startswith("("):
        nx = nx.next_sibling
    return nx if nx is not None and nx.type == "token_tree" and _t(nx).startswith("(") else None


def _rig_send_name(node) -> str:
    if node.type == "identifier":
        return _t(node)
    f = node.child_by_field_name("function")
    if f is not None and f.type == "generic_function":
        f = f.child_by_field_name("function")
    return _t(f.child_by_field_name("field")) if f is not None and f.type == "field_expression" else ""


def _rig_chains(text: str) -> list[str]:
    """Each agent/extractor builder chain in a text: from `.agent(` to its `.build()`."""
    out = []
    for mm in re.finditer(r"\.(?:agent|extractor)\s*(?:::<[^>]*>)?\s*\(", text):
        end = text.find(".build()", mm.end())
        if end < 0 or ";" in text[mm.end():end].replace("\\;", ""):
            continue
        out.append(text[mm.start():end])
    return out


def _rig_settings(chains: list[str]) -> dict:
    """Settings every builder agrees on: model, preamble, max_tokens, temperature (texts, `$` of a macro dropped)."""
    got: dict = {}
    for ch in chains:
        one = {}
        for key, rx in (("model", r"\.(?:agent|extractor)\s*(?:::<[^>]*>)?\s*\("), ("system", r"\.preamble\s*\("),
                        ("max_tokens", r"\.max_tokens\s*\("), ("temperature", r"\.temperature\s*\("),
                        ("tools", r"\.(?:tool|dynamic_tools|mcp_tool)\s*\(")):
            mm = re.search(rx, ch)
            if mm:
                one[key] = _balanced(ch, mm.end() - 1).replace("$", "").strip() or "tools"
        for k in ("model", "system", "max_tokens", "temperature", "tools"):
            got.setdefault(k, []).append(one.get(k))
    return {k: v[0] for k, v in got.items() if v and v[0] is not None and all(x == v[0] for x in v)}


def _macro_def(repo: "Repo", name: str):
    """The text of a `macro_rules! name` in the repository (one definition only)."""
    hits = [mm for mm in repo.mods if re.search(rf"macro_rules!\s*{re.escape(name)}\b", mm.src)]
    if len(hits) != 1:
        return ""
    src = hits[0].src
    at = re.search(rf"macro_rules!\s*{re.escape(name)}\b", src).end()
    o = src.find("{", at)
    depth = 0
    for i in range(o, len(src)):
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[o:i + 1]
    return src[o:]


def _rig_builder_text(repo: "Repo", m: Mod, fn, node) -> str:
    """Where the agent a rig send goes to is built: in the sending function, a repository function it calls (one hop), the
    macro the send sits in, or else the file's builders."""
    body = _t(fn)
    if _rig_chains(body):
        return body
    for c in _walk(fn):
        if c.type == "call_expression":
            hit = repo.resolve_fn(m, fn, c)
            if hit is not None and hit[1] != fn and _rig_chains(_t(hit[1])):
                return _t(hit[1])
    for a in _ancestors(node):
        if a == fn:
            break
        if a.type == "macro_invocation":
            d = _macro_def(repo, _t(a.child_by_field_name("macro")).split("::")[-1])
            if _rig_chains(d):
                return d
    return m.src


def _rig_obj(rd: "Reader", m: Mod, fn, node, ctx: "Ctx"):
    name = _rig_send_name(node)
    o = JObj()
    st = _rig_settings(_rig_chains(_rig_builder_text(rd.repo, m, fn, node)))
    for k in ("model", "system", "max_tokens", "temperature"):
        if st.get(k):
            ex = rd.repo.reparse(st[k].lstrip("&"))
            if ex is not None:
                o[k] = JExpr(ex, ctx)
    if node.type == "identifier":
        tt = _tok_args(node)
        arg = _t(tt)[1:-1].split(",")[0].strip().lstrip("&") if tt is not None else ""
        ex = rd.repo.reparse(arg) if arg else None
        if ex is not None:
            o["prompt"] = JExpr(ex, ctx)
    else:
        an = node.child_by_field_name("arguments")
        args = [a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")]
        if args:
            o["prompt"] = rd.to_j(args[0], ctx)
    if name in RIG_STRUCTURED:
        o["response_format"] = JExpr(rd.repo.reparse('"json_schema"'), ctx)
    if name in RIG_STREAM:
        o["stream"] = JExpr(rd.repo.reparse("true"), ctx)
    provs = set(re.findall(r"\brig(?:_core)?::providers::(\w+)", m.src)) - {"ollama"} or \
        set(re.findall(r"\brig(?:_core)?::providers::(\w+)", m.src))
    o.tname = "rig:" + ("anthropic" if provs == {"anthropic"} else "gemini" if provs == {"gemini"} else "openai_chat")
    return o


def _rig_anchor(fn, node):
    """Where a rig send's reply comes back in the function: the outermost macro call holding it, or the call itself."""
    top = None
    for a in _ancestors(node):
        if a == fn:
            break
        if a.type == "macro_invocation":
            top = a
    return top or node


def _bodies(m: Mod):
    """(node, how, object node or None) for each request body or builder in the file."""
    crate = bool(CRATES.search(m.src))
    rig = _rig_sends(m.src)
    for n in _walk(m.tree.root_node):
        if rig and n.type == "identifier" and _t(n) in rig and n.parent is not None and n.parent.type == "token_tree":
            pv = n.prev_sibling
            if pv is not None and pv.type == "." and _tok_args(n) is not None and _fn_of(n) is not None:
                yield n, "rig"
            continue
        if rig and n.type == "call_expression" and _rig_send_name(n) in rig:
            f = n.child_by_field_name("function")
            if f is not None and (f.type == "field_expression" or f.type == "generic_function"):
                yield n, "rig"
                continue
        if n.type == "macro_invocation" and _t(n.child_by_field_name("macro")).split("::")[-1] == "json":
            if not any(a.type == "macro_invocation" and _t(a.child_by_field_name("macro")).endswith("json") for a in _ancestors(n)):
                yield n, "json"
        elif n.type == "struct_expression":
            nm = _t(n.child_by_field_name("name"))
            if nm.split("::")[-1] != "Self" and not any(a.type == "struct_expression" for a in _ancestors(n)):
                yield n, "struct"
        elif crate and n.type == "call_expression":
            f = n.child_by_field_name("function")
            if f is None:
                continue
            if f.type == "field_expression" and _t(f.child_by_field_name("field")) == "exec_chat":
                yield n, "genai"
                continue
            p = n.parent
            if p is not None and p.type == "field_expression" and p.parent is not None and p.parent.type == "call_expression":
                continue        # not the top of its chain
            if rig and re.search(r"\.(?:agent|extractor)\s*(?:::<[^>]*>)?\s*\(", _t(n)):
                continue        # a rig agent: read at its sends
            if f.type == "field_expression" and re.search(r"\.(max_tokens|max_completion_tokens|max_output_tokens|with_max_tokens|model|preamble|messages)\s*\(", _t(n)) \
                    and re.search(r"\b\w*(Args|Builder|Request\w*)::(default|new|builder)\(|\.agent\(|\.completion_model\(|\bbuilder\(\)", _t(n)):
                yield n, "builder"
        elif crate and n.type == "let_declaration":
            v = n.child_by_field_name("value")
            if v is not None and re.fullmatch(r"\w*(Args|RequestBuilder|Request)::(default|new|builder)\(\)", _t(v)):
                yield n, "builder_var"


# Calls that only look at a request value (serialise it for a log line, measure it), never send it.
LOOK_ONLY = re.compile(r"^(serde_json::to_(string|string_pretty|vec|value|writer)\w*|format|std::mem::size_of_val|\w+::estimate\w*|"
                       r"Ok|Some|(Box|Arc|Rc)::new)$|"
                       r"(^|::|\.)(len|is_empty|clone|hash|fmt)$")


def _more_sends(m: Mod, fn, first) -> list:
    """Other calls after `first` in the same function that send the same request value again (a retry without tools, a
    fallback): each is a send of its own."""
    if fn is None or first is None or first == "return":
        return []
    let = next((a for a in _ancestors(first) if a.type in ("let_declaration", "expression_statement", "assignment_expression")), None)
    an = first.child_by_field_name("arguments")
    arg = _t(an)[1:-1].strip().lstrip("&").replace("mut ", "").strip() if an is not None else ""
    if not re.fullmatch(r"\w+", arg):
        return []
    out = []
    for x in _walk(fn):
        if x.type != "call_expression" or x.start_byte <= (let.end_byte if let is not None else first.end_byte):
            continue
        f, an2 = x.child_by_field_name("function"), x.child_by_field_name("arguments")
        if f is None or an2 is None or _t(f).split(".")[-1].split("::")[-1] != _t(first.child_by_field_name("function")).split(".")[-1].split("::")[-1]:
            continue
        if _t(an2)[1:-1].strip().lstrip("&").strip() == arg and all(not (o.start_byte <= x.start_byte < o.end_byte) for o in out):
            out.append(x)
    return out


def _anchor(m: Mod, fn, node):
    """Where the request is sent (or the reply comes back) in this function: the first call after the body that takes the
    value bound from it, or the call holding it inline. None when it is never used here; 'return' when it is returned."""
    if fn is None:
        return None
    let = next((a for a in _ancestors(node) if a.type == "let_declaration"), None) if node.type != "let_declaration" else node
    if let is not None and _fn_of(let) == fn:
        pat = let.child_by_field_name("pattern")
        name = _t(pat).replace("mut ", "").strip() if pat is not None else ""
        if pat is not None and pat.type == "tuple_pattern" and node.type != "let_declaration":
            # `let (request, extra) = match x { .. => (build(..)?, vec![]) }`: the name at the value's place in the tuple
            tup = next((a for a in _ancestors(node) if a.type == "tuple_expression" and let.start_byte <= a.start_byte), None)
            if tup is not None:
                kids = [c for c in tup.named_children if c.type not in ("line_comment", "block_comment")]
                at = next((i for i, c in enumerate(kids) if c.start_byte <= node.start_byte < c.end_byte), -1)
                names = [_t(c).replace("mut ", "").strip() for c in pat.named_children]
                name = names[at] if 0 <= at < len(names) and len(names) == len(kids) else ""
        if not re.fullmatch(r"\w+", name):
            return None
        for x in _walk(fn):
            if x.type == "call_expression" and x.start_byte > let.end_byte:
                an = x.child_by_field_name("arguments")
                f = x.child_by_field_name("function")
                if f is not None and LOOK_ONLY.search(_t(f)) or an is not None and re.search(rf"&mut\s+{re.escape(name)}\b", _t(an)):
                    continue        # serialised for a log line, measured or changed in place: not sent
                if an is not None and re.search(rf"(^|[\s(&*,]){re.escape(name)}\b(?!\s*\.\s*\w+\s*\()", _t(an)[1:]):
                    return x
                if f is not None and f.type == "field_expression" and _t(f.child_by_field_name("value")) == name and \
                        _t(f.child_by_field_name("field")) in ("send", "build", "prompt", "chat", "send_traced"):
                    return x
        tail = _tail(fn)
        if tail is not None and re.fullmatch(rf"(Ok\()?{re.escape(name)}\)?", _t(tail)):
            return "return"
        blk = let.parent
        last = [c for c in blk.named_children if "comment" not in c.type][-1:] if blk is not None and blk.type == "block" else []
        if last and re.fullmatch(rf"(Ok\()?{re.escape(name)}\)?", _t(last[0])) and tail is not None and \
                tail.start_byte <= blk.start_byte and blk.end_byte <= tail.end_byte:
            return "return"     # the value of a `match` arm or `if` branch that is the function's own value
        return None
    for a in _ancestors(node):
        if a == fn:
            break
        if a.type == "call_expression":
            return a
        if a.type == "return_expression":
            return "return"
    tail = _tail(fn)
    if tail is not None and tail.start_byte <= node.start_byte and node.end_byte <= tail.end_byte:
        return "return"
    return None


def _builder_var(rd: Reader, m: Mod, fn, let, binds: dict | None = None) -> JObj | None:
    """A builder held in a variable and set across statements (`let mut r = XArgs::default(); r.model(..); r.max_tokens(..)`)."""
    pat = let.child_by_field_name("pattern")
    name = _t(pat).replace("mut ", "").strip() if pat is not None else ""
    out = JObj()
    ctx = Ctx(m, fn, fn.end_byte, binds)
    for x in _walk(fn):
        if x.type == "call_expression" and x.start_byte > let.end_byte and (x.parent is None or x.parent.type != "field_expression"):
            base = x
            while base is not None and base.type == "call_expression":
                f = base.child_by_field_name("function")
                base = f.child_by_field_name("value") if f is not None and f.type == "field_expression" else None
            if base is not None and _t(base) == name:
                b = rd.builder_obj(x, ctx)
                if isinstance(b, JObj):
                    for k, v in b.items():
                        if k == "messages" and isinstance(out.get(k), JArr) and isinstance(v, JArr):
                            out[k].extend(v)
                        else:
                            out[k] = v
    out.tname = _t(let.child_by_field_name("value")).split("::")[0]
    return out if _shape(out) or set(out) & set(CAP_KEYS) else None


def _api_hint(repo: Repo, m: Mod, fn, anchor, how: str, tname: str = "") -> str:
    if how == "rig":
        return tname.split(":", 1)[1] if tname.startswith("rig:") else "openai_chat"
    if how in ("builder", "builder_var", "genai"):
        if re.search(r"(?i)anthropic|claude|Messages?Request", tname + " " + m.src[:4000]) and not re.search(r"CreateChatCompletion|ChatCompletion", tname):
            return "anthropic"
        return "openai_responses" if "CreateResponse" in tname else "openai_chat"
    texts = [_t(fn)]
    if anchor is not None and not isinstance(anchor, str):
        hit = repo.resolve_fn(m, fn, anchor)
        if hit is not None:
            texts.append(_t(hit[1]))
            for c in _walk(hit[1]):
                if c.type == "call_expression":
                    h2 = repo.resolve_fn(hit[0], hit[1], c)
                    if h2 is not None and h2[1] != hit[1]:
                        texts.append(_t(h2[1]))
    for t in texts:
        for rx, api in ENDPOINTS:
            if rx.search(t):
                return api
    return ""


def _site(rd: Reader, m: Mod, fn, node, how: str, req: dict, usage: dict, via: dict | None = None, at=None,
          body_from: dict | None = None) -> dict:
    n = at or node
    line = n.start_point[0] + 1
    lines = m.src.splitlines()
    code = (lines[line - 1] if line - 1 < len(lines) else "").strip()[:200]
    model = req["model"]
    api = req["api"]
    provider = "anthropic" if api == "anthropic" or "claude" in model else "google" if api == "gemini" or "gemini" in model else "openai-compatible"
    sym = (f"{_impl_type(fn)}::" if fn is not None and _impl_type(fn) else "") + (_t(fn.child_by_field_name("name")) if fn is not None else "<module>")
    return {"file": m.rel, "line": line, "end_line": n.end_point[0] + 1, "language": "rust", "runtime": "rust", "symbol": sym,
            "function": _t(fn.child_by_field_name("name")) if fn is not None else "", "text": f"{code}|{via.get('file') if via else ''}",
            "code": code, "api": api, "provider": provider, "how": "http" if how in ("json", "struct") else "sdk", "form": how, "model": model, "cap": req["cap"], "cap_key": req["cap_key"],
            "cap_given": req["cap_given"], "structured": req["structured"], "stream": req["stream"], "thinking": req["thinking"],
            "thinking_off": req["thinking_off"], "cache_control": req["cache_control"],
            "usage": {k: usage.get(k, False) for k in ("finish_checked", "text_used", "parsed", "returns_reply")} | {"on_cut": usage.get("on_cut", ""), "reply_name": "",
                                                                                                         "json": usage.get("json")},
            "parts": P.describe(req["msgs"]), "_msgs": req["msgs"], "_schema": None,
            **({"via": via} if via else {}), **({"body_from": body_from} if body_from else {})}


def _key(s: dict) -> tuple:
    v, b = s.get("via") or {}, s.get("body_from") or {}
    return s["file"], s["line"], v.get("line"), v.get("file"), b.get("line"), b.get("file")


def rust_sites(root: Path, files: list[str], max_callers: int = 50) -> list[dict]:
    files = [f for f in files if f.endswith(".rs") and not is_test_path(f) and not re.search(r"(^|/)(benches|examples|target)/", f)]
    repo = Repo(Path(root), files)
    out: list[dict] = []
    seeds: list = []
    for m in repo.mods:
        if not TRIGGER.search(m.src):
            continue
        for node, how in list(_bodies(m)):
            if m.in_test(node):
                continue
            try:
                got = _from_body(repo, m, node, how, max_callers)
            except RecursionError:
                continue
            out += got
            if got:
                seeds.append((m, node, how, got))
    seen, uniq = {}, []
    for s in out:
        k = _key(s)
        if k not in seen:
            seen[k] = s
            uniq.append(s)
    # a request for speech, an image, a transcription or an embedding (async-openai `CreateSpeechRequestArgs`, a body type
    # `ImageGenerationRequest`): no text reply to cut or parse; its callers send it too
    media = set()
    for s in uniq:
        if MEDIA_TYPE.search(s.get("code") or "") and not s.get("via"):
            s["output"] = "media"
            media.add((s["file"], s["line"]))
    for s in uniq:
        v = s.get("via") or {}
        if (v.get("file"), v.get("line")) in media or v and MEDIA_TYPE.search(s.get("code") or ""):
            s["output"] = "media"
    try:
        _far(repo, [(m, node, how, [seen[_key(s)] for s in got]) for m, node, how, got in seeds])
    except RecursionError:
        pass
    return uniq


def _far(repo: Repo, seeds: list) -> None:
    """Parses of a reply's text in functions that get it back through any number of calls (replyflow.follow; the walk up
    stops after HOPS), put on the request's site as `far_json` (as go_extract._far). Ties and "hands the reply back" are
    the walk's own (_callers, _returns); the parse is _local_usage's, read at the call."""
    fns, sd = {}, {}
    for i, (m, node, how, got) in enumerate(seeds):
        fn = _fn_of(node)
        anc = node if how == "genai" else _anchor(m, fn, node)
        if how == "builder" and anc is None:
            anc = node
        if fn is None or anc is None or anc == "return" or not _returns(fn, anc):
            continue
        k = (m.rel, fn.start_byte)
        fns[k] = (m, fn)
        sd.setdefault(k, set()).add(i)
    if not sd:
        return
    nodes: dict = {}

    def callers(k):
        m0, f0 = fns[k]
        out = []
        for cm, cf, call in _callers(repo, m0, f0):
            ck, cl = (cm.rel, cf.start_byte), (cm.rel, call.start_byte)
            fns[ck], nodes[cl] = (cm, cf), (cm, call)
            out.append((ck, cl))
        return out

    def parses(k, cl):
        cm, cf = fns[k]
        call = nodes[cl][1]
        u = _local_usage(repo, cm, cf, call, reply_is_text=True)
        js = u.get("json")
        if not js:
            return []
        name = _t(cf.child_by_field_name("name"))
        return [{**js, "function": name, "symbol": (f"{_impl_type(cf)}::" if _impl_type(cf) else "") + name,
                 "on_bad": u.get("on_cut") or "", "src": {"file": cm.rel, "line": call.start_point[0] + 1}}]

    for p in RF.follow(sd, callers, lambda k, cl: _returns(fns[k][1], nodes[cl][1]), parses):
        for i in p.pop("requests"):
            got = seeds[i][3]
            site = next((s for s in got if not s.get("via")), got[0])
            known = {((s.get("usage") or {}).get("json") or {}).get("line") for s in got if ((s.get("usage") or {}).get("json") or {}).get("file") == p["file"]}
            if p["line"] not in known:
                site.setdefault("far_json", []).append(p)


def _set_later(m: Mod, fn, node) -> list:
    """Fields set on a body after it is built: `body["max_tokens"] = v.into()`, `body.insert("tools".into(), t)` (also through
    `body.as_object_mut()`), each (key, value node, guard): `guard` is the parameter an `if let Some(v) = param` around it
    unwraps (the field is sent only when the caller passes one), else ''."""
    let = node.parent if node.parent is not None and node.parent.type == "let_declaration" else None
    pat = let.child_by_field_name("pattern") if let is not None else None
    name = _t(pat).replace("mut ", "").strip() if pat is not None else ""
    if fn is None or not re.fullmatch(r"\w+", name):
        return []
    names, out = {name}, []
    for x in _walk(fn):
        if x.start_byte < let.end_byte:
            continue
        if x.type in ("let_declaration", "let_condition") and re.search(rf"\b{re.escape(name)}\s*\.\s*as_object_mut\(\)", _t(x.child_by_field_name("value"))):
            names |= {_t(i) for i in _walk(x.child_by_field_name("pattern")) if i.type == "identifier"}
        elif x.type == "assignment_expression":
            left = x.child_by_field_name("left")
            if left is not None and left.type == "index_expression" and left.named_children and _t(left.named_children[0]) in names:
                key = _unq(left.named_children[-1]) if len(left.named_children) > 1 else None
                if key:
                    out.append((key, x.child_by_field_name("right"), _guard(fn, x)))
        elif x.type == "call_expression":
            f = x.child_by_field_name("function")
            an = x.child_by_field_name("arguments")
            args = [a for a in (an.named_children if an is not None else [])]
            if f is not None and f.type == "field_expression" and _t(f.child_by_field_name("field")) == "insert" and len(args) == 2 \
                    and _t(f.child_by_field_name("value")) in names:
                k = args[0]
                while k is not None and k.type in ("call_expression", "field_expression") and not _unq(k):
                    k = k.child_by_field_name("value") if k.type == "field_expression" else k.child_by_field_name("function")
                key = _unq(k)
                if key:
                    out.append((key, args[1], _guard(fn, x)))
    return out


def _choice_free(rd: "Reader", v, depth: int = 0) -> bool:
    """A tool choice that lets the model answer in text: `auto` / `none` on every branch, read through the names handed on."""
    from .jsontext import _FORCED
    if not isinstance(v, JExpr) or v.node is None or depth > 6:
        return isinstance(v, JObj) and _choice_free(rd, v.get("type"), depth + 1)
    t = _t(v.node)
    mm = re.fullmatch(r"(\w+)(?:\s*\.\s*(?:as_ref|clone|cloned|to_owned|into)\(\))*", t.strip())
    if mm:
        got = rd.lookup(mm.group(1), v.ctx)
        return got is not None and _choice_free(rd, JExpr(got[0], got[1]), depth + 1)
    return bool(re.search(r"(?i)\b(auto|none)\b", t)) and not _FORCED.search(re.sub(r"(?i)\btype\b", "", t))


def _guard(fn, x) -> str:
    """The parameter of `fn` an enclosing `if let Some(v) = param` unwraps ('' when none)."""
    params = set(_params(fn))
    for a in _ancestors(x):
        if a == fn:
            break
        if a.type == "if_expression":
            mm = re.match(r"^\s*let\s+Some\s*\(\s*\w+\s*\)\s*=\s*(\w+)\s*$", _t(a.child_by_field_name("condition")))
            if mm and mm.group(1) in params:
                return mm.group(1)
    return ""


def _passes_none(rd: "Reader", name: str, ctx: Ctx, depth: int = 0) -> bool:
    """The caller chain binds the parameter `name` to `None` (through parameters handed on)."""
    got = ctx.binds.get(name) if ctx is not None else None
    if not got or depth > 8:
        return False
    node, cctx = got
    while node is not None and node.type in ("reference_expression", "parenthesized_expression") and node.named_children:
        node = node.named_children[-1]
    t = _t(node).strip()
    if t == "None":
        return True
    return bool(re.fullmatch(r"\w+", t)) and cctx is not None and t in _params(cctx.fn) and _passes_none(rd, t, cctx, depth + 1)


def _json_keys(tt) -> set[str]:
    kids = tt.children
    if len(kids) == 3 and kids[1].type == "token_tree":
        kids = kids[1].children
    return {_unq(a) or "" for a, b in zip(kids, kids[1:]) if a.type == "string_literal" and _t(b) == ":"}


def _obj_of(rd: Reader, m: Mod, fn, node, how: str, binds: dict | None = None):
    ctx = Ctx(m, fn, node.start_byte, binds)
    if how == "json":
        tt = next((c for c in node.children if c.type == "token_tree"), None)
        later = _set_later(m, fn, node)
        later = [(k, v) for k, v, g in later if not (g and _passes_none(rd, g, ctx))     # sent only when the caller passes one
                 and not (k == "tool_choice" and _choice_free(rd, JExpr(v, Ctx(m, fn, v.start_byte, binds))))]
        if tt is None or not _shape(JObj.fromkeys(_json_keys(tt) | {k for k, _ in later})):
            return None
        j = rd.json_tt(tt, ctx)
        if isinstance(j, JObj):
            for k, v in later:
                j.setdefault(k, rd.to_j(v, Ctx(m, fn, v.start_byte, binds)))
        return j if isinstance(j, JObj) and _shape(j) else None
    if how == "struct":
        body = node.child_by_field_name("body")
        names = {_t(fi.child_by_field_name("field")) if fi.type == "field_initializer" else _t(fi)
                 for fi in (body.named_children if body is not None else []) if fi.type in ("field_initializer", "shorthand_field_initializer")}
        ren, ra = _serde(rd.repo, _t(node.child_by_field_name("name")).split("<")[0].split("::")[-1])
        if not _shape(JObj.fromkeys({ren.get(k) or (_camel(k) if ra == "camelCase" else k) for k in names})):
            return None
        j = rd.struct_obj(node, ctx, 0)
        return j if _shape(j) else None
    if how == "builder":
        j = rd.builder_obj(node, ctx)
        return j if isinstance(j, JObj) and (_shape(j) or set(j) & set(CAP_KEYS)) else None
    if how == "builder_var":
        return _builder_var(rd, m, fn, node, binds)
    if how == "rig":
        return _rig_obj(rd, m, fn, node, ctx)
    if how == "genai":
        an = node.child_by_field_name("arguments")
        args = [a for a in (an.named_children if an is not None else []) if a.type not in ("line_comment", "block_comment")]
        if len(args) < 2:
            return None
        o = JObj(model=JExpr(args[0], ctx))
        req = rd.to_j(args[1], ctx)
        if isinstance(req, JObj):
            o.update({k: v for k, v in req.items() if k != "model"})
        if len(args) > 2:
            opts = rd.to_j(args[2], ctx)
            if isinstance(opts, JObj):
                o.update({k: v for k, v in opts.items() if k not in o})
        o.tname = "genai"
        return o
    return None


def _send_helper(repo: Repo, m: Mod, fn, anc):
    """`via` for a body handed to a repository function that sends it (`self.post(&body)` whose body is
    `self.client.post(&url).json(body)...send()`): that function's send line."""
    if anc is None or isinstance(anc, str) or anc.type != "call_expression":
        return None
    hit = repo.resolve_fn(m, fn, anc)
    if hit is None or hit[1] == fn:
        return None
    hm, hf = hit
    for x in _walk(hf):
        if x.type == "call_expression":
            f = x.child_by_field_name("function")
            if f is not None and f.type == "field_expression" and _t(f.child_by_field_name("field")) == "send":
                if re.search(r"\.\s*(?:json|body)\s*\(", _t(hf)):
                    return {"function": _t(hf.child_by_field_name("name")), "file": hm.rel, "line": x.start_point[0] + 1}
    return None


def _chain_send(fn, call):
    """The `.send()` of the request-builder chain a call sits in as an argument (`client.post(u).json(&body(p)).send()`)."""
    if fn is None:
        return None
    for a in _ancestors(call):
        if a == fn:
            break
        if a.type == "call_expression":
            f = a.child_by_field_name("function")
            if f is not None and f.type == "field_expression" and _t(f.child_by_field_name("field")) in ("send", "execute"):
                v = f.child_by_field_name("value")
                if v is not None and v.start_byte <= call.start_byte and call.end_byte <= v.end_byte and \
                        re.search(r"\.\s*(?:json|body|form)\s*\(", _t(v)):
                    return a
    return None


REQ_BUILDER = ("json", "body", "form", "header", "headers", "bearer_auth", "basic_auth", "query", "timeout", "post", "request")


def _builder_returned(fn, anc) -> bool:
    """True when `anc` is a reqwest request-builder step (`.json(&body)`) whose chain never sends and is what the function
    returns (its tail, a match arm or branch of it, or a `return`)."""
    top = anc
    while top.parent is not None and top.parent.type == "field_expression" and top.parent.parent is not None \
            and top.parent.parent.type == "call_expression":
        top = top.parent.parent
    names = re.findall(r"\.\s*(\w+)\s*(?:::<[^>]*>)?\s*\(", _t(top))
    if not names or any(n in ("send", "execute", "send_traced", "await") for n in names) or not set(names) <= set(REQ_BUILDER) | {"clone"}:
        return False
    if "json" not in names and "body" not in names:
        return False
    if any(a.type == "return_expression" for a in _ancestors(top) if fn.start_byte <= a.start_byte):
        return True
    tail = _tail(fn)
    return tail is not None and tail.start_byte <= top.start_byte and top.end_byte <= tail.end_byte


def _from_body(repo: Repo, m: Mod, node, how: str, max_callers: int) -> list[dict]:
    fn = _fn_of(node)
    if fn is None:
        return []
    rd = Reader(repo)
    obj = _obj_of(rd, m, fn, node, how)
    if obj is None:
        return []
    # where it is sent: here, or a function that builds and returns it has its callers send it
    frames = []
    anc = node if how in ("genai",) else _rig_anchor(fn, node) if how == "rig" else _anchor(m, fn, node)
    if how == "builder" and anc is None:
        anc = node
    if anc is not None and anc != "return" and _builder_returned(fn, anc):
        anc = "return"      # `self.client.post(&url).json(&body)` handed back as a RequestBuilder: the caller's `.send()` sends it
    if anc == "return":
        for cm, cf, call in _callers(repo, m, fn)[:max_callers]:
            a2 = _chain_send(cf, call) or _anchor(cm, cf, call)
            if a2 is not None and a2 != "return":
                frames.append([(m, fn, None), (cm, cf, a2, call)])
                frames += [[(m, fn, None), (cm, cf, a3, call)] for a3 in _more_sends(cm, cf, a2)]
            elif a2 == "return" and cf != fn:       # a function that takes the body, changes it and hands it on (stream: true)
                for cm2, cf2, call2 in _callers(repo, cm, cf)[:max_callers]:
                    a3 = _anchor(cm2, cf2, call2)
                    if a3 is not None and a3 != "return" and cf2 not in (fn, cf):
                        frames.append([(m, fn, None), (cm, cf, None, call), (cm2, cf2, a3, call2)])
    elif anc is not None:
        frames.append([(m, fn, anc)])
        if how in ("json", "struct", "builder_var"):
            frames += [[(m, fn, a3)] for a3 in _more_sends(m, fn, anc)]
    if not frames:
        return []
    out: list[dict] = []
    for base in frames:
        rd = Reader(repo)
        chain_ctx = _ctx_for(rd, base)
        req = read_request(rd, _reread(rd, m, fn, node, how, chain_ctx) or obj, "")
        hint = _api_hint(repo, base[-1][0], base[-1][1], base[-1][2], how, getattr(obj, "tname", ""))
        if hint and not ("contents" in obj and hint != "gemini"):
            req = read_request(Reader(repo), _reread(Reader(repo), m, fn, node, how, chain_ctx) or obj, hint) if hint != req["api"] else req
        emb = how in ("json", "struct") and _embeds(obj, [_t(fn)] + [_t(b[1]) for b in base if b[1] is not None])
        # an embeddings body's input is the per-call text, not a head a caller sets: only its model or settings are followed
        follow = _follow(rd, {**req, "msgs": []} if emb else req, base[-1][0], base[-1][1])
        last = base[-1]
        u0 = _local_usage(repo, last[0], last[1], last[2], reply_is_text=False)
        via0 = {"function": _t(fn.child_by_field_name("name")), "file": m.rel, "line": node.start_point[0] + 1} if len(base) > 1 else \
            _send_helper(repo, m, fn, base[0][2])
        # a body built and handed back is reported where a caller sends it (one builder can feed several sends)
        own_at = base[-1][2] if len(base) > 1 else None
        got = _walk_up(repo, base, node, how, u0, follow, via0, own_at, max_callers, m, fn)
        if emb:
            for s in got:       # no text reply: set aside from the reply rules, read by the loop and timeout rules
                s.update(api="embeddings", output="media", embedding=True)
        out += got
    return out


EMBED_URL = re.compile(r"/embeddings\b|/api/embed\b|:(?:batchEmbedContents|embedContent)\b")
CHAT_KEYS = {"messages", "system", "prompt", "contents", "instructions", "tools", "preamble"}


def _embeds(obj, texts: list[str]) -> bool:
    """An embeddings body (`{model, input}` and nothing a chat or Responses request carries) whose type is named for
    embeddings or whose sending function posts to an embeddings path."""
    keys = set(obj)
    if "input" not in keys or keys & CHAT_KEYS:
        return False
    return bool(re.search(r"(?i)embed", getattr(obj, "tname", "") or "")) or any(EMBED_URL.search(t) for t in texts)


def _reread(rd: Reader, m: Mod, fn, node, how: str, ctx: Ctx):
    """The request read again with a caller's arguments bound to the function's parameters."""
    return _obj_of(rd, m, fn, node, how, ctx.binds)


def _ctx_for(rd: Reader, frames) -> Ctx:
    """The origin function's Ctx with each caller's arguments bound, outermost caller last in `frames`."""
    ctx = None
    for i in range(len(frames) - 1, 0, -1):
        cm, cf, _a, call = frames[i][:4]
        callee_m, callee_f = frames[i - 1][0], frames[i - 1][1]
        outer = ctx or Ctx(cm, cf, call.start_byte)
        ctx = rd.bind((callee_m, callee_f), call, outer)
    return ctx or Ctx(frames[0][0], frames[0][1], 0)


def _rank(u: dict) -> int:
    """How bad a cut reply is on one path up: fails, falls back, used as complete, nothing (checked, handed on, unused)."""
    if u["finish_checked"]:
        return 0
    return {"fails": 4, "parse": 4, "default": 3}.get(u["on_cut"], 2 if u["text_used"] and not u["returns_reply"] else 1 if u["returns_reply"] else 0)


def _walk_up(repo: Repo, base, node, how, u0, follow, via0, own_at, max_callers, om, ofn) -> list[dict]:
    """Sites for one origin: the origin itself, and the callers that hand it its prompt (the first caller that does not hand
    its own parameters on). What a cut reply does is read along the reply's path, further up while each hands it back."""
    k0 = len(base) - 1
    stack = [(base, u0, follow, bool(u0["finish_checked"]), u0["text_used"], 0, None if follow else k0)]
    ends: dict = {}         # site frame index path -> (path to the site, worst usage)
    count = 0
    while stack and count < max_callers * 4:
        path, u, fol, checked, used_text, hops, site_k = stack.pop()
        count += 1
        m, fn = path[-1][0], path[-1][1]
        if site_k is None and not fol:
            site_k = len(path) - 1
        decided = checked or u["on_cut"]
        go_up = not decided and (fol or u["returns"]) and hops < HOPS
        callers = [c for c in _callers(repo, m, fn)[:max_callers] if not any(p[1] == c[1] for p in path)] if go_up else []
        if not callers:
            k = site_k if site_k is not None else len(path) - 1
            # handed back further than the reader follows: the caller decides, unless it is already the reply's text
            usage = {"finish_checked": checked, "text_used": used_text, "parsed": bool(u["on_cut"]), "on_cut": u["on_cut"],
                     "returns_reply": bool(not decided and u["returns"] and not used_text), "json": u.get("json")}
            key = tuple((p[0].rel, p[1].start_byte, p[-1].start_byte if len(p) > 3 else -1) for p in path[:k + 1])
            if key not in ends or _rank(usage) > _rank(ends[key][1]):
                ends[key] = (path[:k + 1], usage)
            continue
        for cm, cf, call in callers:
            cu = _local_usage(repo, cm, cf, call, reply_is_text=True)
            np = path + [(cm, cf, call, call)]
            f2 = set()
            if site_k is None:      # still relaying the prompt: does this caller hand its own parameters on?
                rd2 = Reader(repo)
                f2 = _follow(rd2, read_request(rd2, _reread(rd2, om, ofn, node, how, _ctx_for(rd2, np)) or JObj(), ""), cm, cf)
            stack.append((np, cu, f2, checked or cu["finish_checked"], used_text or cu["text_used"], hops + 1, site_k))
    out = []
    origin_done = False
    # a body built and handed back (`base` longer than one): the caller sends it, so the send is the site and `via` (the
    # function that sends) is that caller; the builder is noted as `body_from`
    send = {"function": _t(base[-1][1].child_by_field_name("name")), "file": base[-1][0].rel, "line": own_at.start_point[0] + 1} \
        if len(base) > 1 and own_at is not None and base[-1][1] is not None else None
    for path, usage in ends.values():
        rd = Reader(repo)
        obj = _reread(rd, om, ofn, node, how, _ctx_for(rd, path))
        if obj is None:
            continue
        hint = _api_hint(repo, base[0][0], base[0][1], base[0][2], how, getattr(obj, "tname", "")) or \
            (_api_hint(repo, base[1][0], base[1][1], base[1][2], how, getattr(obj, "tname", "")) if len(base) > 1 else "")
        req = read_request(rd, obj, hint)
        if len(path) == len(base):
            origin_done = True
            # sent by a caller (the origin builds and returns it): the caller's line, in the caller's file
            sm, sf = (base[-1][0], base[-1][1]) if len(base) > 1 else (om, ofn)
            out.append(_site(rd, sm, sf, node, how, req, usage, via=None if send else via0, at=own_at,
                             body_from=via0 if send else None))
        else:
            cm, cf, _a, call = path[-1][:4]
            via = send or {"function": _t(ofn.child_by_field_name("name")), "file": om.rel, "line": node.start_point[0] + 1}
            out.append(_site(rd, cm, cf, call, how, req, usage, via=via, at=call, body_from=via0 if send else None))
    if not origin_done and not out:     # the function that sends it, when no caller was read
        rd = Reader(repo)
        obj = _reread(rd, om, ofn, node, how, _ctx_for(rd, base))
        if obj is not None:
            hint = _api_hint(repo, base[0][0], base[0][1], base[0][2], how, getattr(obj, "tname", ""))
            req = read_request(rd, obj, hint)
            u = {"finish_checked": bool(u0["finish_checked"]), "text_used": u0["text_used"], "parsed": False, "on_cut": "", "returns_reply": True}
            out.append(_site(rd, om, ofn, node, how, req, u, via=None if send else via0, at=own_at, body_from=via0 if send else None))
    return out
