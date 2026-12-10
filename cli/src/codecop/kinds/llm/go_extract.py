"""The llm kind's Go reader: model requests sent from Go, read into the same site shape as the Python and TS readers.

What it reads (tree-sitter, nothing runs):
- SDK calls: sashabaranov/go-openai (`CreateChatCompletion[Stream]`, `CreateCompletion`), openai/openai-go
  (`Chat.Completions.New[Streaming]`, `Responses.New[Streaming]`), anthropic-sdk-go (`Messages.New[Streaming]`, also under
  `Beta`), liushuangls/go-anthropic (`CreateMessages[Stream]`), google.golang.org/genai (`Models.GenerateContent[Stream]`) and
  the older generative-ai-go (`model.GenerateContent` on `client.GenerativeModel(name)`), genai `Models.EmbedContent` (also as a
  method value held in a func-typed field), aws-sdk-go-v2 Bedrock Runtime (`Converse[Stream]` with `InferenceConfig`;
  `InvokeModel` read by its JSON body's shape: an Anthropic Messages body, an embeddings body, an image body), CloudWeGo eino
  chat models (`Generate` / `Stream` with `model.WithMaxTokens(..)` options) and ADK runners (`adk.NewRunner(..).Run`).
- Plain net/http: `http.NewRequest[WithContext]` with POST, `http.Post`, `client.Post`, a resty-style `SetBody(x).Post(url)`,
  to a model API's path, or with a JSON body shaped like a model request. The site is the `Do(req)` that sends it.
- The request as the code builds it: a struct or map literal, then fields set on it (`params.MaxTokens = ...`), request options
  (`option.WithJSONSet`, `SetExtraFields`), a repository function that builds and returns it (its parameters bound to the
  caller's arguments), message lists built with `append`, message helpers (`openai.SystemMessage(x)`,
  `anthropic.NewUserMessage(anthropic.NewTextBlock(x))`, `genai.NewContentFromText`, `{Role: ..., Content: ...}`), text
  from literals, `+`, `fmt.Sprintf`, `strings.Join`, `strings.Builder`, constants of the package or another package of the
  repository, and `//go:embed` files.
- Wrappers: a function whose request reads its own parameters (prompt, messages, model, limit, or the request object itself)
  has its callers read as sites too, the arguments bound to the parameters, up to three hops (as the TS reader does).
- What the code does with the reply: why it stopped checked (`FinishReason`, `StopReason`), the reply handed back to the
  caller, its text used, and parsed (`json.Unmarshal`, or a repository helper that unmarshals) with an error returned
  (`fails`) or a fallback (`default`).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from ...discover.base import read_text
from ..regex.extract import _ancestors, _t, _walk, parser, vendored
from . import jsontext as J, prompt as P, replyflow as RF

TRIGGER = re.compile(r"sashabaranov/go-openai|openai/openai-go|anthropic-sdk-go|go-anthropic|google\.golang\.org/genai|"
                     r"tmc/langchaingo/llms|maximhq/bifrost|ollama/ollama/api|http\.NewRequest|service/bedrockruntime|cloudwego/eino|"
                     r"generative-ai-go|/chat/completions|/v1/messages|[gG]enerateContent|/api/chat|/api/generate|/responses\b|"
                     r"\"max_tokens\"|\"max_completion_tokens\"|maxOutputTokens")
SDK_IMPORT = {"openai": re.compile(r"sashabaranov/go-openai|openai/openai-go"), "anthropic": re.compile(r"anthropic-sdk-go|go-anthropic"),
              "gemini": re.compile(r"google\.golang\.org/genai|generative-ai-go"),
              # langchaingo's model interface (llms.Model: GenerateContent, Call), Bifrost's gateway client, Ollama's own Go client
              "langchaingo": re.compile(r"tmc/langchaingo/llms\b"), "bifrost": re.compile(r"maximhq/bifrost\b"),
              "ollama": re.compile(r"github\.com/ollama/ollama/api\b"),
              # aws-sdk-go-v2 Bedrock Runtime (Converse, InvokeModel) and CloudWeGo eino chat models / ADK runners
              "bedrock": re.compile(r"aws-sdk-go-v2/service/bedrockruntime\b"), "eino": re.compile(r"github\.com/cloudwego/eino\b")}
ENDPOINTS = ((re.compile(r"/chat/completions\b"), "openai_chat"), (re.compile(r"/v1/messages\b|anthropic[\w.]*/(v1/)?messages\b"), "anthropic"),
             (re.compile(r":(stream)?[gG]enerateContent\b"), "gemini"), (re.compile(r"/api/(chat|generate)\b"), "openai_chat"),
             (re.compile(r"/v1/responses\b"), "openai_responses"))
GEMINI_URL_MODEL = re.compile(r"/models/([\w.-]+):(?:stream)?[gG]enerate")
CAP_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "num_predict")
STRUCT_KEYS = ("response_format", "response_schema", "response_json_schema", "tools", "tool_choice", "text", "function_declarations",
               "format", "json_mode")
THINK_KEYS = ("reasoning_effort", "reasoning", "thinking", "thinking_config", "thinking_budget")
THINK_OFF = re.compile(r"""(?i)^"?(none|disabled|off|false|0|nil)"?$|Effort(None|Minimal)?None\b|OfDisabled|"disabled"|\b(budget|ThinkingBudget)\w*\s*:\s*(\w+\.Ptr(\[\w+\])?\()?0\b""")
FINISH = re.compile(r"finish_reason|stop_reason|FinishReason|StopReason|finishReason|stopReason|IncompleteDetails|\"incomplete\"")
TEXT_USE = re.compile(r"\.Choices\s*\[|\.Content\b|\.Text\b|OutputText\(|\.Candidates\b|\.Message\b|\.Parts\b")
ROLE_WORDS = (("system", "system"), ("developer", "developer"), ("user", "user"), ("human", "user"), ("assistant", "assistant"),
              ("model", "assistant"), ("tool", "history"), ("function", "history"))
FN_DECL = ("function_declaration", "method_declaration")
FN_TYPES = FN_DECL + ("func_literal",)
LOOPS = ("for_statement",)
BRANCHES = ("if_statement", "expression_switch_statement", "type_switch_statement", "select_statement", "expression_case",
            "default_case", "type_case", "communication_case")
# Value wrappers of the SDKs: `param.NewOpt(x)`, `openai.Int(x)`, `anthropic.String(x)`, `genai.Ptr[int32](x)`, `int64(x)`.
WRAP_FN = re.compile(r"^(\w+\.)?(NewOpt|Opt|Int|Int64|Int32|String|Float|Bool|Ptr|F|Of|To\w*|ChatModel|Model|ReasoningEffort|int|int32|"
                     r"int64|uint|float32|float64|string)$")
# the message list handed to an eino chat model: `[]*schema.Message{..}`, or a name for one (msgs, input, history)
EINO_MSGS = re.compile(r"(?i)schema\.|messages?\b|msgs|input|history|conversation|prompt|turns")
# InvokeModel bodies by shape: an Anthropic Messages body; an embeddings body (Titan inputText, Cohere texts); an image body
INVOKE_EMBED = {"input_text", "texts", "input_type", "embedding_types", "embedding_config"}
INVOKE_IMAGE = {"task_type", "text_to_image_params", "text_prompts", "image_generation_config", "cfg_scale"}
MAX_HOPS = 4
MAX_DEPTH = 6
STEP_BUDGET = 4000


def _snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    return s.lower()


def _unq(n) -> str:
    """The value of a Go string literal node."""
    s = _t(n)
    if n.type == "raw_string_literal":
        return s[1:-1]
    body = s[1:-1]
    return re.sub(r"\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{2}|.)", _esc, body)


def _esc(m) -> str:
    c = m.group(1)
    simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
    if c in simple:
        return simple[c]
    if c[0] in "uUx":
        try:
            return chr(int(c[1:], 16))
        except ValueError:
            return c
    return c


def _strip(n):
    """Parentheses, `&x`, `*x`, and the SDKs' value wrappers around a value."""
    for _ in range(8):
        if n is None:
            return None
        if n.type == "parenthesized_expression" and n.named_children:
            n = n.named_children[0]
        elif n.type == "unary_expression" and _t(n.child_by_field_name("operator")) in ("&", "*"):
            n = n.child_by_field_name("operand")
        elif n.type == "type_conversion_expression":
            n = n.child_by_field_name("operand")
        elif n.type == "call_expression" and WRAP_FN.match(_callee(n)) and len(_args(n)) == 1:
            n = _args(n)[0]
        else:
            return n
    return n


def _fallback_of(stmt, name: str) -> bool:
    """`stmt` sits in `if name <= 0 {` / `== 0` / `== ""` / `== nil` / `len(name) == 0`: a default for an empty value."""
    for a in _ancestors(stmt):
        if a.type in FN_TYPES:
            return False
        if a.type == "if_statement":
            cond = _t(a.child_by_field_name("condition"))
            n = re.escape(name)
            return bool(re.fullmatch(rf"\s*({n}\s*(<=\s*0|==\s*0|==\s*\"\"|==\s*nil)|len\({n}\)\s*==\s*0)\s*", cond))
    return False


def _callee(call) -> str:
    f = call.child_by_field_name("function")
    if f is not None and f.type in ("generic_type",):
        f = f.child_by_field_name("type")
    return re.sub(r"\[.*\]$", "", _t(f)) if f is not None else ""


def _args(call) -> list:
    a = call.child_by_field_name("arguments")
    return [c for c in a.named_children if c.type != "comment"] if a is not None else []


def _chain(f) -> list[str]:
    out = []
    while f is not None and f.type == "selector_expression":
        out.append(_t(f.child_by_field_name("field")))
        f = f.child_by_field_name("operand")
        while f is not None and f.type == "call_expression":       # `client.R().SetBody(x).Post(url)`
            f = f.child_by_field_name("function")
    if f is not None and f.type == "identifier":
        out.append(_t(f))
    return out[::-1]


def _fn_of(n):
    return next((a for a in _ancestors(n) if a.type in FN_TYPES), None)


def _top_fn(n):
    fn = n if n is not None and n.type in FN_DECL else None
    for a in _ancestors(n):
        if a.type in FN_DECL:
            fn = a
    return fn


def _fn_name(fn) -> str:
    if fn is None:
        return ""
    if fn.type == "func_literal":
        return _fn_name(_fn_of(fn))
    return _t(fn.child_by_field_name("name"))


def _recv_type(fn) -> str:
    r = fn.child_by_field_name("receiver") if fn is not None and fn.type == "method_declaration" else None
    if r is None:
        return ""
    return re.sub(r"[\s*]|\[.*\]", "", _t(next((c.child_by_field_name("type") for c in r.named_children
                                                 if c.type == "parameter_declaration"), None)))


def _symbol(fn) -> str:
    if fn is None:
        return "<module>"
    top = fn if fn.type in FN_DECL else _top_fn(fn) or fn
    rt = _recv_type(top)
    return f"{rt}.{_fn_name(top)}" if rt else _fn_name(top) or "<module>"


def _params(fn) -> list[tuple[str, str]]:
    """(name, type) of a function's parameters in order (variadic last)."""
    ps = fn.child_by_field_name("parameters") if fn is not None else None
    out = []
    for p in ps.named_children if ps is not None else []:
        if p.type not in ("parameter_declaration", "variadic_parameter_declaration"):
            continue
        ty = _t(p.child_by_field_name("type"))
        names = [c for c in p.children if c.type == "identifier"]
        for c in names or [None]:
            out.append((_t(c) if c is not None else "_", ty))
    return out


def _model_const(name: str) -> str:
    """`openai.GPT4oMini`, `openai.ChatModelGPT5`, `anthropic.ModelClaudeSonnet4_5`, `openai.O1Mini` -> the model's name."""
    s = re.sub(r"^(ChatModel|Model|ResponsesModel)", "", name)
    if not re.match(r"(?i)(gpt|o\d|claude|gemini|chatgpt|codex|text|davinci)", s):
        return ""
    s = re.sub(r"Dot", ".", s)
    s = re.sub(r"(?<=[a-zA-Z])(?=\d)|(?<=\d)(?=[A-Z])|(?<=[a-z])(?=[A-Z])|_", "-", s).lower()
    s = re.sub(r"(\d)-(\d)", r"\1-\2", s)
    return re.sub(r"-+", "-", s).strip("-")


class Mod:
    def __init__(self, repo: Repo, rel: str, src: str):
        self.repo, self.rel, self.src = repo, rel, src
        self.b = src.encode("utf-8", "replace")
        self.tree = parser("go").parse(self.b)
        self.dir = os.path.dirname(rel)
        self.imports: dict[str, str] = {}
        self.funcs: dict[str, list] = {}
        self.consts: dict[str, object] = {}
        self.embeds: dict[str, str] = {}
        self._writes: dict = {}
        imports = "\n".join(_t(n) for n in self.tree.root_node.named_children if n.type == "import_declaration")
        self.sdks = {k: bool(rx.search(imports)) for k, rx in SDK_IMPORT.items()}
        root = self.tree.root_node
        for n in root.named_children:
            if n.type == "import_declaration":
                for sp in _walk(n):
                    if sp.type != "import_spec":
                        continue
                    path = _unq(sp.child_by_field_name("path")) if sp.child_by_field_name("path") is not None else ""
                    nm = sp.child_by_field_name("name")
                    alias = _t(nm) if nm is not None else ""
                    if alias:
                        self.imports[alias] = path
                        continue
                    parts = path.split("/")
                    last = parts[-2] if re.match(r"^v\d+$", parts[-1]) and len(parts) > 1 else parts[-1]
                    words = [w for w in re.split(r"[-.]", last) if w not in ("go", "sdk")]
                    for a in {"".join(words), words[0] if words else last}:     # anthropic-sdk-go is package anthropic
                        self.imports.setdefault(a, path)
            elif n.type in FN_DECL:
                self.funcs.setdefault(_t(n.child_by_field_name("name")), []).append(n)
            elif n.type in ("const_declaration", "var_declaration"):
                for sp in _walk(n):
                    if sp.type not in ("const_spec", "var_spec"):
                        continue
                    names = [c for c in sp.children if c.type == "identifier"]
                    val = sp.child_by_field_name("value")
                    vals = val.named_children if val is not None and val.type == "expression_list" else [val] if val is not None else []
                    for i, nm in enumerate(names):
                        if i < len(vals):
                            self.consts[_t(nm)] = vals[i]
                    prev = sp.prev_sibling if sp.prev_sibling is not None and sp.prev_sibling.type == "comment" else \
                        n.prev_sibling if n.prev_sibling is not None and n.prev_sibling.type == "comment" else None
                    if prev is not None and _t(prev).startswith("//go:embed") and names:
                        pat = _t(prev).split(None, 1)[1].strip() if len(_t(prev).split(None, 1)) > 1 else ""
                        p = Path(repo.root) / self.dir / pat
                        if "*" not in pat and p.is_file() and p.stat().st_size < 2_000_000:
                            self.embeds[_t(names[0])] = read_text(p) or ""

    def where(self, n) -> str:
        return f"{self.rel}:{n.start_point[0] + 1}"

    def writes(self, fn) -> dict:
        """name -> [(op, rhs, index, stmt)] for the assignments in a function's body (not in nested function literals)."""
        key = (fn.start_byte, fn.end_byte) if fn is not None else None
        if key in self._writes:
            return self._writes[key]
        out: dict = {}
        body = fn.child_by_field_name("body") if fn is not None else None
        stack = [body] if body is not None else []
        while stack:
            n = stack.pop()
            if n.type == "func_literal":
                continue
            stack.extend(reversed(n.children))
            if n.type in ("short_var_declaration", "assignment_statement"):
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                op = _t(n.child_by_field_name("operator")) if n.type == "assignment_statement" else ":="
                ls = left.named_children if left is not None else []
                rs = right.named_children if right is not None else []
                for i, lh in enumerate(ls):
                    if lh.type == "identifier":
                        rhs, idx = (rs[i], 0) if len(rs) == len(ls) else (rs[0] if rs else None, i)
                        out.setdefault(_t(lh), []).append((op, rhs, idx, n))
                    elif lh.type == "selector_expression" and op in ("=", ":="):
                        out.setdefault(_t(lh), []).append(("field", rs[i] if i < len(rs) else None, 0, n))
            elif n.type == "var_spec":
                names = [c for c in n.children if c.type == "identifier"]
                val = n.child_by_field_name("value")
                vals = val.named_children if val is not None and val.type == "expression_list" else []
                for i, nm in enumerate(names):
                    rhs, idx = (vals[i], 0) if len(vals) == len(names) else (vals[0] if vals else None, i)
                    out.setdefault(_t(nm), []).append(("var", rhs, idx, n))
            elif n.type == "range_clause":
                left = n.child_by_field_name("left")
                for lh in left.named_children if left is not None else []:
                    out.setdefault(_t(lh), []).append(("range", None, 0, n))
        self._writes[key] = out
        return out


class Repo:
    def __init__(self, root: Path, files: list[str]):
        self.root = Path(root)
        self.files = files
        self.mods: dict[str, Mod | None] = {}
        self.by_dir: dict[str, list[str]] = {}
        for f in files:
            self.by_dir.setdefault(os.path.dirname(f), []).append(f)
        self.modules: list[tuple[str, str]] = []        # (dir, module path) of each go.mod
        dirs = {""}
        for d in self.by_dir:
            while d and d not in dirs:
                dirs.add(d)
                d = os.path.dirname(d)
        for gm in sorted(dirs, key=len, reverse=True):     # the innermost module first
            p = self.root / gm / "go.mod"
            txt = read_text(p) if p.is_file() else ""
            m = re.search(r"(?m)^module\s+(\S+)", txt or "")
            if m:
                self.modules.append((gm, m.group(1)))
        self._methods: dict[str, int] | None = None
        self._fields: dict | None = None
        self._ifaces: dict | None = None

    def mod(self, rel: str) -> Mod | None:
        if rel not in self.mods:
            src = read_text(self.root / rel)
            try:
                self.mods[rel] = Mod(self, rel, src) if src and not vendored(rel, src) else None
            except Exception:       # noqa: BLE001 -- an unparsable file is left out
                self.mods[rel] = None
        return self.mods[rel]

    def dir_of(self, path: str) -> str | None:
        for d, mp in self.modules:
            if path == mp or path.startswith(mp + "/"):
                rest = path[len(mp):].lstrip("/")
                cand = os.path.normpath(os.path.join(d, rest)) if rest or d else ""
                cand = "" if cand == "." else cand
                if cand in self.by_dir:
                    return cand
        return None

    def pkg_mods(self, d: str) -> list[Mod]:
        return [m for m in (self.mod(f) for f in self.by_dir.get(d, []) if not f.endswith("_test.go")) if m is not None]

    def const(self, d: str, name: str):
        for m in self.pkg_mods(d):
            if name in m.embeds:
                return m, "embed", m.embeds[name]
            if name in m.consts:
                return m, "const", m.consts[name]
        return None

    def func(self, d: str, name: str):
        for m in self.pkg_mods(d):
            for fn in m.funcs.get(name, []):
                if fn.type == "function_declaration":
                    return m, fn
        return None

    def method_count(self, name: str) -> int:
        if self._methods is None:
            self._methods = {}
            for f in self.files:
                if f.endswith("_test.go"):
                    continue
                for mm in re.finditer(r"(?m)^func\s*\([^)]*\)\s*(\w+)\s*[\[(]", read_text(self.root / f) or ""):
                    self._methods[mm.group(1)] = self._methods.get(mm.group(1), 0) + 1
        return self._methods.get(name, 0)

    def field_type(self, tdir: str, tname: str, field: str) -> tuple[str, str]:
        """(package dir, type name) of `field` in the struct type `tname` declared in the package at `tdir`."""
        if self._fields is None:
            self._fields = {}
            rx = re.compile(r"(?ms)^type\s+(\w+)\s+struct\s*\{(.*?)^\}")
            for f in self.files:
                if f.endswith("_test.go"):
                    continue
                for mm in rx.finditer(read_text(self.root / f) or ""):
                    for line in mm.group(2).splitlines():
                        fm = re.match(r"\s*(\w+(?:\s*,\s*\w+)*)\s+([\w.*\[\]]+)", line)
                        if fm:
                            for fname in re.split(r"\s*,\s*", fm.group(1)):
                                self._fields.setdefault((os.path.dirname(f), mm.group(1), fname), (f, fm.group(2)))
        got = self._fields.get((tdir, tname, field))
        if not got:
            return "", ""
        return self.qualified(got[0], got[1])

    def interface(self, d: str, name: str) -> set[str]:
        """The method names of the interface type `name` declared in the package at `d` (empty if it is not one)."""
        if self._ifaces is None:
            self._ifaces = {}
            rx = re.compile(r"(?ms)^type\s+(\w+)(?:\[[^\]]*\])?\s+interface\s*\{(.*?)^\}")
            for f in self.files:
                if f.endswith("_test.go"):
                    continue
                for mm in rx.finditer(read_text(self.root / f) or ""):
                    self._ifaces[(os.path.dirname(f), mm.group(1))] = set(re.findall(r"(?m)^\s*(\w+)\s*\(", mm.group(2)))
        return self._ifaces.get((d, name), set())

    def qualified(self, rel: str, ty: str) -> tuple[str, str]:
        """(package dir, bare name) of a type written in the file `rel` (`*llm.Client` -> the llm package's dir, Client)."""
        ty = re.sub(r"^[*\[\]]+|\[.*\]$", "", ty.strip())
        if "." in ty:
            pkg, name = ty.split(".", 1)
            m = self.mod(rel)
            d = self.dir_of(m.imports.get(pkg, "")) if m is not None else None
            return (d if d is not None else "?" + pkg), name
        return os.path.dirname(rel), ty


class Ev:
    """Reads expressions of one function as of a position: `bind` maps a parameter to (the caller's Ev, the argument)."""

    def __init__(self, m: Mod, fn, pos: int, bind: dict | None = None, steps: list | None = None, depth: int = 0, outer: Ev | None = None):
        self.m, self.fn, self.pos, self.bind = m, fn, pos, bind or {}
        self.params = {n for n, _ in _params(fn)} if fn is not None else set()
        self.ptypes = dict(_params(fn)) if fn is not None else {}
        self.used: set[str] = set()
        self.steps = steps if steps is not None else [0, False]
        self.depth = depth
        if outer is None and fn is not None and fn.type == "func_literal":     # a closure reads the names of the function around it
            outer = Ev(m, _fn_of(fn), fn.start_byte, None, self.steps, depth)
        self.outer = outer
        if outer is not None:
            self.used = outer.used

    @property
    def cache_control(self) -> bool:
        return bool(self.steps[1])

    @cache_control.setter
    def cache_control(self, v: bool) -> None:
        self.steps[1] = self.steps[1] or v

    def at(self, pos: int) -> Ev:
        e = Ev.__new__(Ev)
        e.__dict__.update(self.__dict__)
        e.pos = pos
        return e

    def _tick(self) -> bool:
        self.steps[0] += 1
        return self.steps[0] < STEP_BUDGET and self.depth < MAX_DEPTH

    # --- names ----------------------------------------------------------------------------------------------------------
    def lookup(self, name: str):
        """('bind', ev, node) | ('param', name) | ('local', [(ev, op, rhs, idx, stmt, sure)]) | ('const', ev, node) |
        ('embed', text) | None."""
        if name in self.bind:
            ev, node = self.bind[name]
            return ("bind", ev, node)
        if self.fn is not None:
            ws = [w for w in self.m.writes(self.fn).get(name, []) if w[3].start_byte < self.pos and w[0] != "field"]
            if ws:
                out = []
                for op, rhs, idx, stmt in ws:
                    sure = all(a.start_byte <= self.pos < a.end_byte for a in _ancestors(stmt)
                               if a.type in ("block",) and self.fn.start_byte <= a.start_byte and a != self.fn.child_by_field_name("body"))
                    out.append((self.at(stmt.start_byte), op, rhs, idx, stmt, sure))
                return ("local", out)
            if name in self.params:
                return ("param", name)
            if self.outer is not None:
                return self.outer.lookup(name)
        got = self.m.repo.const(self.m.dir, name)
        if got:
            gm, how, v = got
            return ("embed", v) if how == "embed" else ("const", Ev(gm, None, 0, None, self.steps, self.depth + 1), v)
        return None

    def current(self, name: str):
        """The write of a local that holds as of `pos`: the last sure one, and the writes that may replace it after it."""
        lk = self.lookup(name)
        if lk is None or lk[0] != "local":
            return lk, None, []
        ws = lk[1]
        sure = [w for w in ws if w[5] and w[1] in (":=", "=", "var")]
        base = sure[-1] if sure else None
        later = [w for w in ws if (base is None or w[4].start_byte > base[4].start_byte) and w is not base]
        return lk, base, later

    def field_sets(self, name: str, after: int) -> dict:
        """`name.Field = v` written after `after` and before `pos`: {snake field: (ev, v)}."""
        out = {}
        if self.fn is None:
            return out
        for k, ws in self.m.writes(self.fn).items():
            if not k.startswith(name + ".") or k.count(".") != 1:
                continue
            for op, rhs, idx, stmt in ws:
                if op == "field" and after <= stmt.start_byte < self.pos and rhs is not None:
                    out[_snake(k.split(".", 1)[1])] = (self.at(stmt.start_byte), rhs)
        return out

    # --- objects --------------------------------------------------------------------------------------------------------
    def obj(self, n):
        """The fields of a struct or map value: {snake key: (ev, node)}; None when it can't be read."""
        if not self._tick():
            return None
        n = _strip(n)
        if n is None:
            return None
        if n.type == "composite_literal":
            return self._literal_fields(n.child_by_field_name("body"))
        if n.type == "literal_value":
            return self._literal_fields(n)
        if n.type == "identifier":
            lk, base, later = self.current(_t(n))
            if lk is None:
                return None
            if lk[0] == "bind":
                return lk[1].obj(lk[2])
            if lk[0] == "param":
                self.used.add(lk[1])
                # a parameter whose fields this function sets (`agent.MaxTokens = n`): those fields, the rest unread
                return self.field_sets(_t(n), self.fn.start_byte) or None if self.fn is not None else None
            if lk[0] == "const":
                return lk[1].obj(lk[2])
            if lk[0] != "local" or base is None:
                return None
            ev, op, rhs, idx, stmt, _ = base
            got = ev.obj_of_call(rhs, idx) if idx else ev.obj(rhs)
            if got is None:
                return None
            got = dict(got)
            got.update(self.field_sets(_t(n), stmt.start_byte))
            got.update(self._options_on(_t(n), stmt.start_byte))
            return got
        if n.type == "selector_expression":
            base = self.obj(n.child_by_field_name("operand"))
            fld = _snake(_t(n.child_by_field_name("field")))
            if base is not None and fld in base:
                ev, v = base[fld]
                return ev.obj(v)
            return None
        if n.type == "call_expression":
            return self.obj_of_call(n, 0)
        return None

    def _literal_fields(self, body) -> dict:
        out = {}
        for el in body.named_children if body is not None else []:
            if el.type != "keyed_element":
                continue
            kv = [c for c in el.named_children if c.type != "comment"]
            if len(kv) != 2:
                continue
            k, v = kv
            k = k.named_children[0] if k.type == "literal_element" and k.named_children else k
            v = v.named_children[0] if v.type == "literal_element" and v.named_children else v
            if k.type in ("interpreted_string_literal", "raw_string_literal"):
                key = _snake(_unq(k))
            elif k.type in ("identifier", "field_identifier"):
                key = _snake(_t(k))
            else:
                continue
            out[key] = (self, v)
            if "cache_control" in _t(v).lower() or "CacheControl" in _t(v):
                self.cache_control = True
        return out

    def _options_on(self, name: str, after: int) -> dict:
        """`name.SetExtraFields(map[string]any{...})`: those keys as fields."""
        out = {}
        body = self.fn.child_by_field_name("body") if self.fn is not None else None
        for c in _walk(body) if body is not None else []:
            if c.type == "call_expression" and after <= c.start_byte < self.pos and _callee(c) == f"{name}.SetExtraFields" and _args(c):
                out.update(self.obj(_args(c)[0]) or {})
        return out

    def obj_of_call(self, call, idx: int):
        """The value a repository function returns (its `idx`th result), read with its parameters bound to the arguments."""
        call = _strip(call)
        if call is None or call.type != "call_expression" or not self._tick():
            return None
        tgt = self.target(call)
        if tgt is None:
            return None
        ev, ret = tgt
        if ret is None:
            return None
        rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
        if idx >= len(rs):
            return None
        return ev.obj(rs[idx])

    def target(self, call):
        """(Ev bound to the call's arguments, the callee's last return statement) for a function of the repository."""
        f = call.child_by_field_name("function")
        if f is not None and f.type in ("index_expression", "generic_type"):     # Parse[T](x)
            f = f.child_by_field_name("operand") or f.child_by_field_name("type")
        got = None
        if f is not None and f.type == "identifier":
            got = self.m.repo.func(self.m.dir, _t(f))
            if got is None and self.m.funcs.get(_t(f)):
                got = (self.m, self.m.funcs[_t(f)][0])
        elif f is not None and f.type == "selector_expression":
            op = f.child_by_field_name("operand")
            if op is not None and op.type == "identifier" and _t(op) in self.m.imports and self.lookup(_t(op)) is None:
                d = self.m.repo.dir_of(self.m.imports[_t(op)])
                got = self.m.repo.func(d, _t(f.child_by_field_name("field"))) if d is not None else None
        if got is None and f is not None and f.type == "selector_expression":    # a method: by the receiver's type, or a unique name
            got = _method(self.m.repo, self.m, self.fn, f)
        if got is None:
            return None
        gm, gfn = got
        rets = [r for r in _walk(gfn) if r.type == "return_statement" and _fn_of(r) == gfn and r.named_children]
        if not rets:
            return None
        ev = Ev(gm, gfn, rets[-1].start_byte, _bind_args(self, call, gfn), self.steps, self.depth + 1)
        return ev, rets[-1]

    # --- text -----------------------------------------------------------------------------------------------------------
    def text(self, n, model: bool = False) -> list[P.Part]:
        if n is None:
            return []
        if not self._tick():
            return P.unk(_t(n), self.m.where(n))
        w = self.m.where(n)
        n0 = n
        n = _strip(n)
        if n is None:
            return P.unk(_t(n0), w)
        t = n.type
        if t in ("interpreted_string_literal", "raw_string_literal"):
            return P.lit(_unq(n), w)
        if t in ("int_literal", "float_literal"):
            return P.lit(_t(n), w)
        if t in ("true", "false", "nil"):
            return P.lit(_t(n), w)
        if t == "binary_expression" and _t(n.child_by_field_name("operator")) == "+":
            return self.text(n.child_by_field_name("left"), model) + self.text(n.child_by_field_name("right"), model)
        if t == "identifier":
            return self._name_text(_t(n), n, model)
        if t == "selector_expression":
            op, fld = n.child_by_field_name("operand"), _t(n.child_by_field_name("field"))
            if op is not None and op.type == "identifier" and _t(op) in self.m.imports and self.lookup(_t(op)) is None:
                path = self.m.imports[_t(op)]
                d = self.m.repo.dir_of(path)
                if d is not None:
                    got = self.m.repo.const(d, fld)
                    if got:
                        gm, how, v = got
                        return P.lit(v, w) if how == "embed" else Ev(gm, None, 0, None, self.steps, self.depth + 1).text(v, model)
                    return P.unk(_t(n), w)
                mc = _model_const(fld) if model or re.search(r"(?i)model|gpt|claude|gemini", fld) else ""
                if mc:
                    return P.lit(mc, w)
                eff = re.match(r"^ReasoningEffort(None|Minimal|Low|Medium|High|XHigh|Max)$", fld)
                if eff:
                    return P.lit(eff.group(1).lower(), w)
                role = next((r for k, r in ROLE_WORDS if re.search(rf"(?i)Role{k}$|^{k}$", fld)), "")
                return P.lit(role, w) if role else P.unk(_t(n), w)
            base = self.obj(op)
            if base is not None and _snake(fld) in base:
                ev, v = base[_snake(fld)]
                return ev.text(v, model)
            root = _t(op).split(".")[0].split("[")[0]
            lk = self.lookup(root) if re.match(r"^\w+$", root) else None
            if lk is not None and lk[0] == "param":
                self.used.add(root)
                return P.var(_t(n), w)
            if lk is None and op.type == "identifier":     # `c.model` on the method's receiver: what the constructor sets
                got = self._ctor_field(_t(op), fld, model)
                if got is not None:
                    return got
            if lk is not None and lk[0] == "bind" and op.type == "identifier":
                ev, node = lk[1], lk[2]
                un = _strip(node)
                if un is not None and un.type in ("identifier", "selector_expression"):
                    return ev.text_of_selector(un, fld, model)
            return P.unk(_t(n), w)
        if t == "call_expression":
            return self._call_text(n, model)
        if t == "index_expression":
            return P.var(_t(n), w) if self._roots_param(n) else P.unk(_t(n), w)
        return P.unk(_t(n), w)

    def _ctor_field(self, recv: str, fld: str, model: bool):
        """The value the package's constructor gives a field of the receiver's type (`&T{model: model}` with
        `if model == "" { model = "x" }`): fixed text only, else None."""
        top = self.fn if self.fn is None or self.fn.type in FN_DECL else _top_fn(self.fn)
        if top is None or top.type != "method_declaration" or not self._tick():
            return None
        r = top.child_by_field_name("receiver")
        if not any(_t(x) == recv for c in (r.named_children if r is not None else []) for x in c.children if x.type == "identifier"):
            return None
        ty = _recv_type(top)
        for pm in self.m.repo.pkg_mods(self.m.dir):
            for lit in _walk(pm.tree.root_node):
                if lit.type != "composite_literal" or re.sub(r"^\w+\.|\[.*\]$", "", _t(lit.child_by_field_name("type"))) != ty:
                    continue
                fn = _fn_of(lit)
                ev = Ev(pm, fn, lit.start_byte, None, self.steps, self.depth + 1)
                f = ev._literal_fields(lit.child_by_field_name("body"))
                if fld in f or _snake(fld) in f:
                    v = f.get(fld) or f[_snake(fld)]
                    got = v[0].text(v[1], model)
                    if got and P.static(got):
                        return got
        return None

    def text_of_selector(self, operand, fld: str, model: bool) -> list[P.Part]:
        base = self.obj(operand)
        if base is not None and _snake(fld) in base:
            ev, v = base[_snake(fld)]
            return ev.text(v, model)
        root = _t(operand).split(".")[0]
        lk = self.lookup(root) if re.match(r"^\w+$", root) else None
        if lk is not None and lk[0] == "param":
            self.used.add(root)
            return P.var(f"{_t(operand)}.{fld}", self.m.where(operand))
        if lk is not None and lk[0] == "bind" and operand.type == "identifier":
            un = _strip(lk[2])
            if un is not None and un.type in ("identifier", "selector_expression"):
                return lk[1].text_of_selector(un, fld, model)
        return P.unk(f"{_t(operand)}.{fld}", self.m.where(operand))

    def _roots_param(self, n) -> bool:
        root = re.match(r"\w+", _t(n))
        lk = self.lookup(root.group(0)) if root else None
        if lk is not None and lk[0] == "param":
            self.used.add(root.group(0))
            return True
        return False

    @staticmethod
    def _ranged(ws) -> None:
        """`for _, m := range messages`: the parameter ranged over is read."""
        for ev, op, rhs, idx, stmt, _ in ws:
            r = stmt.child_by_field_name("right") if op == "range" else None
            if r is not None:
                ev._roots_param(r)

    def _name_text(self, name: str, n, model: bool) -> list[P.Part]:
        w = self.m.where(n)
        lk, base, later = self.current(name)
        if lk is None:
            return P.unk(name, w)
        if lk[0] == "bind":
            return lk[1].text(lk[2], model)
        if lk[0] == "param":
            self.used.add(name)
            return P.var(name, w)
        if lk[0] == "embed":
            return P.lit(lk[1], w)
        if lk[0] == "const":
            return lk[1].text(lk[2], model)
        ws = lk[1]
        if any(op == "range" for _, op, *_ in ws):
            self._ranged(ws)
            return P.var(name, w)
        if self._is_builder(ws):
            return self._builder_text(name, ws, model)
        if base is None:
            sets = [x for x in ws if x[1] in (":=", "=", "var") and x[2] is not None]
            if model and sets:     # a default the code sets when the configured value is empty stands for it
                for ev, op, rhs, idx, stmt, _ in sets:
                    got = ev.text(rhs, True) if not idx else []
                    if got and P.static(got):
                        return got
            return P.var(name, w) if sets else P.unk(name, w)
        ev, op, rhs, idx, stmt, _ = base
        if rhs is None:     # `var p string` set in the branches that follow: one of those values
            vals = [e2.text(r2, model) for e2, op2, r2, i2, s2, _ in later if op2 == "=" and r2 is not None and not i2][:4]
            if not vals:
                return P.unk(name, w)
            out = vals[0]
            for v in vals[1:]:
                out = P.either(out, v, name, w)
            return out
        out = ev.text_of_call(rhs, idx, model) if idx else ev.text(rhs, model)
        for ev2, op2, rhs2, idx2, stmt2, sure2 in later:
            if op2 == "+=" and rhs2 is not None:
                inloop = any(a.type in LOOPS for a in _ancestors(stmt2) if a.start_byte > (self.fn.start_byte if self.fn else 0))
                out = out + (P.var(name, w) if inloop else ev2.text(rhs2, model))
            elif op2 in ("=", ":=") and rhs2 is not None:
                if P.static(out) and P.text_of(out) not in ("", "0") and _fallback_of(stmt2, name):
                    continue        # `if x <= 0 { x = d }`: a default for an empty value, which this one is not
                alt = ev2.text(rhs2, model) if not idx2 else P.unk(name, w)
                if model and P.static(out):
                    continue
                if len(alt) > len(out) and [(p.kind, p.text) for p in alt[:len(out)]] == [(p.kind, p.text) for p in out]:
                    out = out + P.var(name, w)      # `p = p0 + extra` in a branch: p0, then a part that changes
                else:
                    out = P.either(out, alt, name, w)
        return out

    def text_of_call(self, call, idx: int, model: bool) -> list[P.Part]:
        tgt = self.target(_strip(call)) if _strip(call) is not None and _strip(call).type == "call_expression" else None
        if tgt is None:
            return P.unk(_t(call), self.m.where(call))
        ev, ret = tgt
        rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
        return ev.text(rs[idx], model) if idx < len(rs) else P.unk(_t(call), self.m.where(call))

    def _is_builder(self, ws) -> bool:
        return any(re.search(r"strings\.Builder|bytes\.Buffer", _t(x[2]) if x[2] is not None else _t(x[4])) for x in ws[:1])

    def _builder_text(self, name: str, ws, model: bool) -> list[P.Part]:
        """`var b strings.Builder; b.WriteString(x); fmt.Fprintf(&b, f, ...)` up to `pos`."""
        stmt = ws[0][4]
        body = self.fn.child_by_field_name("body") if self.fn is not None else None
        out: list[P.Part] = []
        for c in _walk(body) if body is not None else []:
            if c.type != "call_expression" or not (stmt.start_byte < c.start_byte < self.pos):
                continue
            cal, args = _callee(c), _args(c)
            inloop = any(a.type in LOOPS for a in _ancestors(c) if a.start_byte > stmt.start_byte)
            if cal in (f"{name}.WriteString", f"{name}.Write", f"{name}.WriteByte", f"{name}.WriteRune") and args:
                out += P.var(name, self.m.where(c)) if inloop else self.at(c.start_byte).text(args[0], model)
            elif cal == "fmt.Fprintf" and len(args) >= 2 and re.sub(r"^&", "", _t(args[0])) == name:
                out += P.var(name, self.m.where(c)) if inloop else self.at(c.start_byte)._sprintf(args[1:])
            elif cal in ("fmt.Fprint", "fmt.Fprintln") and args and re.sub(r"^&", "", _t(args[0])) == name:
                for a in args[1:]:
                    out += P.var(name, self.m.where(c)) if inloop else self.at(c.start_byte).text(a, model)
        return out or P.unk(name, self.m.where(stmt))

    def _sprintf(self, args) -> list[P.Part]:
        fmt = self.text(args[0])
        if not P.static(fmt):
            return fmt + [p for a in args[1:] for p in self.text(a)]
        s = P.text_of(fmt)
        out: list[P.Part] = []
        rest = list(args[1:])
        pos = 0
        for m in re.finditer(r"%(?:\[\d+\])?[-+# 0]*\d*(?:\.\d+)?([a-zA-Z%])", s):
            out += P.lit(s[pos:m.start()], self.m.where(args[0]))
            pos = m.end()
            if m.group(1) == "%":
                out += P.lit("%", self.m.where(args[0]))
            elif rest:
                out += self.text(rest.pop(0))
        out += P.lit(s[pos:], self.m.where(args[0]))
        return out

    def _call_text(self, n, model: bool) -> list[P.Part]:
        w = self.m.where(n)
        cal, args = _callee(n), _args(n)
        if cal == "fmt.Sprintf" and args:
            return self._sprintf(args)
        if cal in ("fmt.Sprint", "fmt.Sprintln"):
            return [p for a in args for p in self.text(a)]
        if cal == "strings.Join" and len(args) == 2:
            items = _strip(args[0])
            sep = P.text_of(self.text(args[1]))
            if items is not None and items.type == "composite_literal":
                out: list[P.Part] = []
                for i, el in enumerate(c for c in (items.child_by_field_name("body").named_children if items.child_by_field_name("body") else [])
                                       if c.type == "literal_element"):
                    out += (P.lit(sep, w) if i else []) + self.text(el.named_children[0] if el.named_children else el)
                return out
            return P.var(_t(n), w) if self._roots_param(args[0]) else P.unk(_t(n), w)
        if cal in ("strings.TrimSpace", "strings.TrimSuffix", "strings.TrimPrefix", "strings.Trim", "strings.ToLower", "strings.ToUpper",
                   "strings.ReplaceAll", "strings.Replace", "string", "[]byte") and args:
            return self.text(args[0], model)
        if re.match(r"^(time\.(Now|Since)|uuid\.|rand\.)", cal) or re.search(r"\.(Format|Unix\w*)$", cal) and "time" in _t(n):
            return P.var(_t(n), w)
        if re.search(r"\.String$", cal):
            op = n.child_by_field_name("function").child_by_field_name("operand")
            if op is not None and op.type == "identifier":
                return self._name_text(_t(op), op, model)
        if cal in ("os.Getenv", "viper.GetString") or re.search(r"(?i)getenv", cal):
            return P.same(_t(n), w)
        if cal == "min" and len(args) >= 2:     # the builtin: a limit clamped to room left is at most its fixed argument
            nums = [int(P.text_of(x)) for x in (self.text(a, model) for a in args) if P.static(x) and P.text_of(x).isdigit()]
            if nums:
                return P.lit(str(min(nums)), w)
        tgt = self.target(n)
        if tgt is not None:
            ev, ret = tgt
            rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
            if rs:
                return ev.text(rs[0], model)
        return P.var(_t(n), w) if any(self._roots_param(a) for a in args) and not self.target(n) else P.unk(_t(n), w)

    # --- messages -------------------------------------------------------------------------------------------------------
    def messages(self, n, history: bool = False) -> list[P.Message]:
        if n is None:
            return []
        if not self._tick():
            return [P.Message("history", P.unk(_t(n), self.m.where(n)))]
        w = self.m.where(n)
        n = _strip(n)
        if n is None:
            return []
        if n.type == "composite_literal":
            body = n.child_by_field_name("body")
            ty = _t(n.child_by_field_name("type"))
            if ty.startswith("[]") or ty.startswith("[..."):
                out = []
                for el in body.named_children if body is not None else []:
                    if el.type == "literal_element" and el.named_children:
                        out += self.message(el.named_children[0])
                return out
            return self.message(n)
        if n.type == "identifier":
            lk, base, later = self.current(_t(n))
            if lk is None:
                return [P.Message("history", P.unk(_t(n), w))]
            if lk[0] == "bind":
                return lk[1].messages(lk[2])
            if lk[0] == "param":
                self.used.add(_t(n))
                return [P.Message("history", P.var(_t(n), w))]
            if lk[0] == "const":
                return lk[1].messages(lk[2])
            if lk[0] != "local":
                return [P.Message("history", P.unk(_t(n), w))]
            ws = lk[1]
            if base is None:
                if not ws:
                    return [P.Message("history", P.unk(_t(n), w))]
                base = ws[0]
                later = ws[1:]
            ev, op, rhs, idx, stmt, _ = base
            out = ev.messages_of_call(rhs, idx) if idx else ev.messages(rhs) if rhs is not None else []
            for ev2, op2, rhs2, idx2, stmt2, sure2 in later:
                if rhs2 is None or op2 not in ("=", ":="):
                    continue
                inloop = any(a.type in LOOPS for a in _ancestors(stmt2) if self.fn is not None and a.start_byte > self.fn.start_byte)
                r2 = _strip(rhs2)
                if r2 is not None and r2.type == "call_expression" and _callee(r2) == "append" and _args(r2) and _t(_args(r2)[0]) == _t(n):
                    for a in _args(r2)[1:]:
                        if inloop or a.next_sibling is not None and _t(a.next_sibling) == "...":
                            for root in re.findall(r"\b[A-Za-z_]\w*", _t(a))[:6]:     # items of a parameter's list
                                lk2 = ev2.lookup(root)
                                if lk2 is not None and lk2[0] == "local":
                                    ev2._ranged(lk2[1])
                                elif lk2 is not None and lk2[0] == "param":
                                    ev2.used.add(root)
                            out.append(P.Message("history", P.var(_t(a), ev2.m.where(a))))
                        else:
                            out += ev2.message(a)
                elif sure2:
                    out = ev2.messages(rhs2)
                else:
                    out = out + [P.Message("history", P.var(_t(n), w))]
            return out
        if n.type == "call_expression":
            cal, args = _callee(n), _args(n)
            if cal == "append" and args:
                out = self.messages(args[0])
                for a in args[1:]:
                    if a.next_sibling is not None and _t(a.next_sibling) == "...":
                        out += self.messages(a)
                    else:
                        out += self.message(a)
                return out
            if cal == "make":
                return []
            if re.search(r"(^|\.)Text$", cal) and args:      # genai.Text(prompt): []*Content of one user turn
                return [P.Message("user", self.text(args[0]))]
            if self.target(n) is not None:
                return self.messages_of_call(n, 0)
            return self.message(n)
        if n.type == "selector_expression":
            base = self.obj(n.child_by_field_name("operand"))
            fld = _snake(_t(n.child_by_field_name("field")))
            if base is not None and fld in base:
                ev, v = base[fld]
                return ev.messages(v)
            if self._roots_param(n):
                return [P.Message("history", P.var(_t(n), w))]
            root = re.match(r"\w+", _t(n))
            lk = self.lookup(root.group(0)) if root else None
            if lk is not None and lk[0] == "bind" and n.child_by_field_name("operand").type == "identifier":
                un = _strip(lk[2])
                if un is not None:
                    b2 = lk[1].obj(un)
                    if b2 is not None and fld in b2:
                        return b2[fld][0].messages(b2[fld][1])
                    if lk[1]._roots_param(un):
                        return [P.Message("history", P.var(_t(n), w))]
        return [P.Message("history", P.unk(_t(n), w))]

    def messages_of_call(self, call, idx: int) -> list[P.Message]:
        tgt = self.target(_strip(call)) if _strip(call) is not None and _strip(call).type == "call_expression" else None
        if tgt is None:
            return [P.Message("history", P.unk(_t(call), self.m.where(call)))]
        ev, ret = tgt
        rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
        return ev.messages(rs[idx]) if idx < len(rs) else []

    def message(self, n) -> list[P.Message]:
        """One message: an SDK helper (`openai.SystemMessage(x)`), a `{Role, Content}` literal, a map, genai Content."""
        w = self.m.where(n)
        n = _strip(n)
        if n is None:
            return []
        if n.type == "call_expression":
            cal, args = _callee(n), _args(n)
            name = cal.rsplit(".", 1)[-1]
            role = next((r for k, r in ROLE_WORDS if re.search(rf"(?i){k}", name)), "")
            if "cache_control" in _t(n) or "CacheControl" in _t(n):
                self.cache_control = True
            tgt = self.target(n)
            if tgt is not None and re.search(r"cache_control|CacheControl", _t(tgt[1].parent.parent) if tgt[1].parent is not None and tgt[1].parent.parent is not None else ""):
                self.cache_control = True
            if tgt is not None:         # a helper of the repository that makes the message: read what it returns
                ev, ret = tgt
                rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
                if rs:
                    return ev.message(rs[0])
            if name == "TextParts" and args:      # langchaingo llms.TextParts(llms.ChatMessageTypeSystem, text...)
                rt = _t(args[0]).lower()
                role = next((r for k, r in ROLE_WORDS if k in rt), "history")
                return [P.Message(role, [p for a in args[1:] for p in self.text(a)])]
            if re.search(r"NewContentFromText|NewContentFromParts", name) and args:
                r2 = P.text_of(self.text(args[1])) if len(args) > 1 else "user"
                role = next((r for k, r in ROLE_WORDS if k in r2.lower()), "user")
                return [P.Message(role, self._content(args[0]))]
            if role and re.search(r"(?i)message|content|turn|^new", name):
                parts: list[P.Part] = []
                for a in args:
                    parts += self._content(a)
                return [P.Message(role, parts)]
            if tgt is not None:
                ev, ret = tgt
                rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
                if rs:
                    return ev.message(rs[0])
            return [P.Message("history", P.unk(_t(n), w))]
        if n.type in ("composite_literal", "literal_value"):
            f = self.obj(n) or {}
            if "role" in f:
                rt = P.text_of(f["role"][0].text(f["role"][1])).lower() or _t(f["role"][1]).lower()
                role = next((r for k, r in ROLE_WORDS if k in rt), "history")
            else:
                role = "user"
            parts = []
            for k in ("content", "text", "parts", "multi_content", "of_string"):
                if k in f:
                    parts += f[k][0]._content(f[k][1])
            if "of_system" in f or "of_user" in f or "of_assistant" in f or "of_developer" in f:
                k = next(k for k in ("of_system", "of_developer", "of_user", "of_assistant") if k in f)
                inner = f[k][0].obj(f[k][1]) or {}
                if "content" in inner:
                    return [P.Message(k[3:], inner["content"][0]._content(inner["content"][1]))]
            return [P.Message(role, parts)] if parts or "role" in f else [P.Message("history", P.unk(_t(n), w))]
        if n.type in ("identifier", "selector_expression"):
            lk = self.lookup(_t(n)) if n.type == "identifier" else None
            if lk is not None and lk[0] == "local":
                self._ranged(lk[1])
                _, base, _ = self.current(_t(n))
                if base is not None and base[2] is not None:
                    return base[0].message(base[2])
            if lk is not None and lk[0] == "bind":
                return lk[1].message(lk[2])
            if self._roots_param(n):
                return [P.Message("history", P.var(_t(n), w))]
        return [P.Message("history", P.unk(_t(n), w))]

    def _content(self, n) -> list[P.Part]:
        """Message content: text, or a list of blocks / parts whose `Text` fields are read in order."""
        u = _strip(n)
        if u is None:
            return []
        if u.type == "composite_literal" and _t(u.child_by_field_name("type")).startswith("[]"):
            out: list[P.Part] = []
            body = u.child_by_field_name("body")
            for el in body.named_children if body is not None else []:
                if el.type == "literal_element" and el.named_children:
                    out += self._content(el.named_children[0])
            return out
        if u.type in ("composite_literal", "literal_value"):
            f = self.obj(u) or {}
            if "cache_control" in f:
                self.cache_control = True
            for k in ("text", "content", "of_string", "value"):      # Bedrock blocks: &types.ContentBlockMemberText{Value: x}
                if k in f:
                    return f[k][0]._content(f[k][1])
            if "of_text" in f:
                return f["of_text"][0]._content(f["of_text"][1])
            return P.unk(_t(u), self.m.where(u))
        if u.type == "call_expression" and re.search(r"(?i)(TextBlock|TextPart|NewPartFromText|ContentPart|Text)$", _callee(u)) and _args(u):
            return self.text(_args(u)[0])
        return self.text(u)

    def lits(self, n) -> list[P.Part]:
        """Tool definitions: every string written in the value (names, descriptions, schemas), as fixed text."""
        u = _strip(n)
        if u is None:
            return []
        if u.type == "identifier":
            lk, base, _ = self.current(_t(u))
            if lk is not None and lk[0] == "local" and base is not None and base[2] is not None:
                return base[0].lits(base[2])
            if lk is not None and lk[0] == "bind":
                return lk[1].lits(lk[2])
            if lk is not None and lk[0] == "const":
                return lk[1].lits(lk[2])
            if lk is not None and lk[0] == "param":
                self.used.add(_t(u))
                return P.var(_t(u), self.m.where(u))
            return P.unk(_t(u), self.m.where(u))
        if u.type == "call_expression" and self.target(u) is not None:
            ev, ret = self.target(u)
            rs = ret.named_children[0].named_children if ret.named_children and ret.named_children[0].type == "expression_list" else ret.named_children
            return ev.lits(rs[0]) if rs else []
        strs = [x for x in _walk(u) if x.type in ("interpreted_string_literal", "raw_string_literal")]
        if not strs:
            return P.unk(_t(u), self.m.where(u))
        return P.lit(" ".join(_unq(s) for s in strs), self.m.where(u))

    def int_of(self, n) -> int | None:
        parts = self.text(n)
        v = P.text_of(parts).replace("_", "")
        return int(v) if P.static(parts) and v.isdigit() else None


def _method(repo: Repo, m: Mod, fn, f):
    """(Mod, method declaration) that `x.M(...)` calls: M on the type of x, or the only method named M in the repository."""
    name = _t(f.child_by_field_name("field"))
    d, ty = _type_of(repo, m, fn, f.child_by_field_name("operand"))
    if ty:
        for pm in repo.pkg_mods(d):
            for x in pm.funcs.get(name, []):
                if x.type == "method_declaration" and _recv_type(x) == ty:
                    return pm, x
        return None
    if repo.method_count(name) != 1:
        return None
    for f2 in repo.files:
        if f2.endswith("_test.go") or not re.search(rf"\)\s*{re.escape(name)}\s*[\[(]", read_text(repo.root / f2) or ""):
            continue
        pm = repo.mod(f2)
        for x in pm.funcs.get(name, []) if pm is not None else []:
            if x.type == "method_declaration":
                return pm, x
    return None


def _bind_args(cev: Ev, call, fn) -> dict:
    ps = _params(fn)
    args = _args(call)
    out = {}
    for i, (name, ty) in enumerate(ps):
        if i < len(args) and name != "_" and not ty.startswith("..."):
            out[name] = (cev, args[i])
    return out


# --- requests ---------------------------------------------------------------------------------------------------------

def _api(m: Mod, ev: Ev, call):
    """(api, how, request node, extra args) of a call that sends a model request, or None."""
    f = call.child_by_field_name("function")
    if f is None or f.type != "selector_expression":
        if f is not None and _t(f) == "http.Post":
            return _http(m, ev, call, _args(call)[0] if _args(call) else None, _args(call)[2] if len(_args(call)) > 2 else None)
        return None
    ch = _chain(f)
    last = ch[-1] if ch else ""
    args = _args(call)
    has = m.sdks
    if has["openai"] and last in ("CreateChatCompletion", "CreateChatCompletionStream", "CreateCompletion", "CreateCompletionStream") and len(args) >= 2:
        return "openai_chat", "sdk", args[1], args
    if has["openai"] and ch[-3:-1] == ["Chat", "Completions"] and last in ("New", "NewStreaming") and len(args) >= 2:
        return "openai_chat", "sdk", args[1], args
    if has["openai"] and ch[-2:-1] == ["Responses"] and last in ("New", "NewStreaming") and len(args) >= 2:
        return "openai_responses", "sdk", args[1], args
    if has["anthropic"] and ch[-2:-1] == ["Messages"] and last in ("New", "NewStreaming") and len(args) >= 2:
        return "anthropic", "sdk", args[1], args
    if has["anthropic"] and last in ("CreateMessages", "CreateMessagesStream") and len(args) >= 2:
        return "anthropic", "sdk", args[1], args
    if (has["langchaingo"] or last in ("GenerateContent", "Call") and len(args) >= 2 and
            _type_of(m.repo, m, ev.fn, f.child_by_field_name("operand"))[0] == "?llms") and \
            last in ("GenerateContent", "Call") and len(args) >= 2 and ch[-2:-1] != ["Models"] and \
            not (has["gemini"] and len(args) == 4) and _lc_model(m, ev, f.child_by_field_name("operand"), last):
        # langchaingo's llms.Model: model.GenerateContent(ctx, messages, opts...), model.Call(ctx, prompt, opts...); the
        # options (llms.WithMaxTokens(n), llms.WithJSONMode(), ...) set the request
        return "openai_chat", "langchain", (args[1] if last == "GenerateContent" else None), args
    if has["langchaingo"] and _t(f) == "llms.GenerateFromSinglePrompt" and len(args) >= 3 and _lc_model(m, ev, args[1], "GenerateContent"):
        return "openai_chat", "langchain", None, [args[0]] + args[2:]
    if has["bifrost"] and last in ("ChatCompletionRequest", "ChatCompletionStreamRequest", "ResponsesRequest", "ResponsesStreamRequest",
                                   "TextCompletionRequest") and len(args) >= 2:
        return ("openai_responses" if last.startswith("Responses") else "openai_chat"), "sdk", args[1], args
    if has["ollama"] and last in ("Chat", "Generate") and len(args) >= 2 and re.search(r"(Chat|Generate)Request\b", _url_text(ev, args[1])):
        return "openai_chat", "sdk", args[1], args
    if has["bedrock"] and last in ("Converse", "ConverseStream", "InvokeModel", "InvokeModelWithResponseStream") and len(args) >= 2 \
            and _lc_model(m, ev, f.child_by_field_name("operand"), last):
        # aws-sdk-go-v2: svc.Converse(ctx, &bedrockruntime.ConverseInput{...}); InvokeModel's body is the provider's own JSON
        return ("bedrock_invoke" if last.startswith("Invoke") else "bedrock_converse"), "sdk", args[1], args
    if has["eino"] and last in ("Generate", "Stream") and len(args) >= 2 and EINO_MSGS.search(_t(args[1])) \
            and _lc_model(m, ev, f.child_by_field_name("operand"), last):
        # eino's model.BaseChatModel: cm.Generate(ctx, []*schema.Message{...}, model.WithMaxTokens(n)); a type of the
        # repository that declares Generate is a wrapper, read where it calls the model it holds
        return "openai_chat", "eino", args[1], args
    if has["eino"] and last in ("Run", "Query") and len(args) >= 2 and len(ch) == 2:
        lk, base, _ = ev.current(ch[0])
        if base is not None and base[2] is not None and _callee(_strip(base[2]) or base[2]).endswith("NewRunner"):
            return "openai_chat", "eino_adk", base[2], args      # adk.NewRunner(ctx, adk.RunnerConfig{Agent: a}).Run(ctx, msgs)
    if has["gemini"] and len(args) >= 3 and (last == "EmbedContent" and ch[-2:-1] == ["Models"] or
                                             len(args) == 4 and "EmbedContentConfig" in _t(args[3])):
        # also the method value held in a field of a func type (`s.embed = client.Models.EmbedContent`)
        return "embeddings", "sdk", args[3] if len(args) > 3 else None, args     # client.Models.EmbedContent(ctx, model, contents, cfg)
    if has["gemini"] and last in ("GenerateContent", "GenerateContentStream") and (ch[-2:-1] == ["Models"] or
                                                                              len(args) == 4 and "GenerateContentConfig" in m.src):
        # client.Models.GenerateContent(ctx, model, contents, config), also through an interface held for tests
        return "gemini", "sdk", args[3] if len(args) > 3 else None, args
    if has["gemini"] and last in ("GenerateContent", "GenerateContentStream") and len(ch) == 2:
        lk, base, _ = ev.current(ch[0])
        if base is not None and base[2] is not None and _callee(_strip(base[2]) or base[2]).endswith("GenerativeModel"):
            return "gemini_model", "sdk", base[2], args
    if last in ("NewRequest", "NewRequestWithContext") and ch[0] == "http":
        a = args[1:] if last == "NewRequestWithContext" else args
        if len(a) >= 3 and re.search(r"POST|MethodPost", _src_of(ev, a[0])):
            return _http(m, ev, call, a[1], a[2])
        return None
    if last == "Post" and len(args) >= 3:
        return _http(m, ev, call, args[0], args[2])
    if last == "Post" and len(args) == 1:       # resty: client.R().SetBody(x).Post(url)
        n = f.child_by_field_name("operand")
        while n is not None and n.type == "call_expression":
            if _callee(n).endswith("SetBody") and _args(n):
                return _http(m, ev, call, args[0], _args(n)[0], raw=True)
            fn = n.child_by_field_name("function")
            n = fn.child_by_field_name("operand") if fn is not None and fn.type == "selector_expression" else None
    return None


def _src_of(ev: Ev, n, depth: int = 0) -> str:
    """The code a name stands for: a parameter's argument in the caller, a local's value (`method` -> `http.MethodPost`)."""
    u = _strip(n)
    if u is None or u.type != "identifier" or depth > 3:
        return _t(n)
    lk, base, _ = ev.current(_t(u))
    if lk is not None and lk[0] == "bind":
        return _src_of(lk[1], lk[2], depth + 1)
    if base is not None and base[2] is not None:
        return _src_of(base[0], base[2], depth + 1)
    return _t(n)


def _lc_model(m: Mod, ev: Ev, op, name: str) -> bool:
    """`x.GenerateContent` / `x.Call` on a langchaingo model, not on a type of the repository that declares the method (an
    adapter or a wrapper of the repository is read where it calls the SDK)."""
    d, ty = _type_of(m.repo, m, ev.fn, op)
    if ty:
        for pm in m.repo.pkg_mods(d) if d is not None else []:
            if any(x.type == "method_declaration" and _recv_type(x) == ty for x in pm.funcs.get(name, [])):
                return False
    return True


def _lc_options(ev: Ev, args: list, depth: int = 0) -> dict:
    """langchaingo call options as request fields: llms.WithMaxTokens(n), WithModel(m), WithJSONMode(), WithTemperature(t),
    also gathered in a slice handed on with `opts...` (`opts = append(opts, llms.WithMaxTokens(n))`)."""
    out: dict = {}
    keys = {"WithMaxTokens": "max_tokens", "WithModel": "model", "WithJSONMode": "json_mode", "WithResponseMIMEType": "response_mime_type",
            "WithThinkingMode": "thinking", "WithReasoningEffort": "reasoning_effort", "WithFunctions": "tools", "WithTools": "tools",
            "WithToolChoice": "tool_choice", "WithStreamingFunc": "streaming_func"}
    for a in args:
        u = _strip(a.named_children[0] if a.type == "variadic_argument" and a.named_children else a)
        if u is None:
            continue
        if u.type == "call_expression":
            k = keys.get(_callee(u).rsplit(".", 1)[-1])
            if k:
                out[k] = (ev, _args(u)[0] if _args(u) else u)
        elif u.type == "identifier" and depth < 2:
            lk = ev.lookup(_t(u))
            if lk is not None and lk[0] == "local":
                for w in lk[1]:
                    r = _strip(w[2]) if w[2] is not None else None
                    if r is None:
                        continue
                    items = _args(r)[1:] if r.type == "call_expression" and _callee(r) == "append" else \
                        [el.named_children[0] for el in (r.child_by_field_name("body").named_children if r.type == "composite_literal"
                                                         and r.child_by_field_name("body") is not None else []) if el.named_children]
                    out.update(_lc_options(w[0], items, depth + 1))
            elif lk is not None and lk[0] == "bind":
                out.update(_lc_options(lk[1], [lk[2]], depth + 1))
    return out


def _payload(ev: Ev, n, raw: bool = False):
    """The value serialised into a request body: `bytes.NewReader(b)` with `b, _ := json.Marshal(x)` -> x."""
    for _ in range(6):
        u = _strip(n)
        if u is None:
            return None
        if u.type == "call_expression":
            cal = _callee(u)
            if re.search(r"^(bytes\.(NewReader|NewBuffer|NewBufferString)|strings\.NewReader)$", cal) and _args(u):
                n = _args(u)[0]
                continue
            if cal in ("json.Marshal", "json.MarshalIndent", "sonic.Marshal", "jsoniter.Marshal") and _args(u):
                return _args(u)[0]
            return u if raw else None
        if u.type == "identifier":
            lk, base, _ = ev.current(_t(u))
            if lk is not None and lk[0] == "local" and base is not None and base[2] is not None:
                ev, n = base[0], base[2]
                continue
            if lk is not None and lk[0] == "bind":
                ev, n = lk[1], lk[2]
                continue
            return u if raw else None
        return u if raw else None
    return None


def _shape(keys: set) -> str:
    if "messages" in keys and ({"model", "max_tokens", "max_completion_tokens", "temperature", "stream"} & keys):
        return "anthropic" if "system" in keys else "openai_chat"
    if "contents" in keys and ({"generation_config", "system_instruction", "safety_settings"} & keys or len(keys) <= 3):
        return "gemini"
    if "input" in keys and "model" in keys and ({"instructions", "max_output_tokens", "reasoning", "text"} & keys):
        return "openai_responses"
    return ""


def _http(m: Mod, ev: Ev, call, url, body, raw: bool = False):
    pay = _payload(ev, body, raw) if body is not None else None
    keys = set(ev.obj(pay) or {}) if pay is not None else set()
    utext = _url_text(ev, url) if url is not None else ""
    for rx, api in ENDPOINTS:
        if rx.search(utext):
            if api == "openai_chat" and "/api/" in utext and not keys & {"messages", "prompt"}:
                continue
            return api, "http", pay, [url]
    api = _shape(keys)
    return (api, "http", pay, [url]) if api else None


def _url_text(ev: Ev, n, depth: int = 0) -> str:
    """The URL as written: its rendered text, and the text of every write of a name in it (a URL chosen per provider)."""
    out = [P.text_of(ev.text(n)), _t(n)]
    if depth < 3:
        for x in _walk(n):
            if x.type == "identifier":
                lk = ev.lookup(_t(x))
                if lk is not None and lk[0] == "local":
                    out += [_url_text(w[0], w[2], depth + 1) for w in lk[1] if w[2] is not None]
                elif lk is not None and lk[0] == "const":
                    out.append(P.text_of(lk[1].text(lk[2])))
                elif lk is not None and lk[0] == "bind":
                    out.append(_url_text(lk[1], lk[2], depth + 1))
    return " ".join(out)


def _plain_schema(ev: Ev, n, depth: int = 0):
    """A JSON schema written as a Go literal (jsonschema.Definition, genai.Schema, a map[string]any, an SDK's input schema
    param) as plain data; None when it can't be read."""
    if depth > 12 or n is None:
        return None
    u = _strip(n)
    if u is not None and u.type == "identifier":
        lk, base, _ = ev.current(_t(u))
        if lk is not None and lk[0] in ("const", "bind"):
            return _plain_schema(lk[1], lk[2], depth + 1)
        if lk is not None and lk[0] == "local" and base is not None and base[2] is not None:
            return _plain_schema(base[0], base[2], depth + 1)
        return None
    if u is None or u.type not in ("composite_literal", "literal_value"):
        return None
    body = u.child_by_field_name("body") if u.type == "composite_literal" else u
    raw = {}
    for el in body.named_children if body is not None else []:
        kv = [c for c in el.named_children if c.type != "comment"] if el.type == "keyed_element" else []
        if len(kv) != 2:
            continue
        k = kv[0].named_children[0] if kv[0].type == "literal_element" and kv[0].named_children else kv[0]
        v = kv[1].named_children[0] if kv[1].type == "literal_element" and kv[1].named_children else kv[1]
        key = _unq(k) if k.type in ("interpreted_string_literal", "raw_string_literal") else _t(k)
        raw[key] = v
    low = {re.sub(r"_", "", k).lower(): v for k, v in raw.items()}
    out: dict = {}
    if "type" in low:
        tt = P.text_of(ev.text(low["type"])) or _t(low["type"])
        out["type"] = re.sub(r"^(Type)", "", tt.rsplit(".", 1)[-1]).lower()
    if "properties" in low:
        pu = _strip(low["properties"])
        if pu is not None and pu.type == "identifier":
            got = _plain_schema(ev, pu, depth + 1)
            pu = None if got is None else pu
        props = {}
        pb = pu.child_by_field_name("body") if pu is not None and pu.type == "composite_literal" else pu
        for el in pb.named_children if pb is not None else []:
            kv = [c for c in el.named_children if c.type != "comment"] if el.type == "keyed_element" else []
            if len(kv) != 2:
                continue
            k = kv[0].named_children[0] if kv[0].type == "literal_element" and kv[0].named_children else kv[0]
            v = kv[1].named_children[0] if kv[1].type == "literal_element" and kv[1].named_children else kv[1]
            name = _unq(k) if k.type in ("interpreted_string_literal", "raw_string_literal") else P.text_of(ev.text(k))
            props[name] = _plain_schema(ev, v, depth + 1) or {}
        out["properties"] = props
        out.setdefault("type", "object")
    if "items" in low:
        out["items"] = _plain_schema(ev, low["items"], depth + 1)
    if "enum" in low:
        out["enum"] = [1]
    for k, dst in (("maxitems", "maxItems"), ("maxlength", "maxLength")):
        if k in low:
            got = ev.int_of(low[k])
            if got is not None:
                out[dst] = got
    if "description" in low:
        out["description"] = P.text_of(ev.text(low["description"]))
    return out or None


def _tool_schema(ev: Ev, call, fields: dict):
    """The reply's schema when the request makes the model call one tool: tool_choice / a function-calling mode that
    forces a call, or a single tool whose call the code reads back. The reply is then that tool's arguments."""
    tools = fields.get("tools") or fields.get("functions")
    if tools is None:
        return None
    tev, tnode = tools
    forced = False
    for k in ("tool_choice", "function_call", "tool_config"):
        if k in fields:
            fev, fv = fields[k]
            txt = _t(fv) + " " + P.text_of(fev.text(fv)) + " " + " ".join((fev.obj(fv) or {}).keys())
            obj = fev.obj(fv) or {}
            if "function_calling_config" in obj:
                txt += " " + _t(obj["function_calling_config"][1])
            if not re.search(r"(?i)\b(auto|none)\b|ModeAuto|ModeNone|OfAuto|OfNone", txt) or re.search(r"(?i)name|Any\b|ModeAny|required|OfTool|OfFunction", txt):
                forced = True
    decls = []      # (Ev, a tool's or function's declaration node)
    def collect(e, n, depth=0):
        u = _strip(n)
        if u is None or depth > 6:
            return
        if u.type == "identifier":
            lk, base, _ = e.current(_t(u))
            if lk is not None and lk[0] in ("const", "bind"):
                collect(lk[1], lk[2], depth + 1)
            elif lk is not None and lk[0] == "local" and base is not None and base[2] is not None:
                collect(base[0], base[2], depth + 1)
            return
        if u.type == "composite_literal" and _t(u.child_by_field_name("type")).startswith("[]"):
            for el in (u.child_by_field_name("body").named_children if u.child_by_field_name("body") is not None else []):
                if el.type == "literal_element" and el.named_children:
                    collect(e, el.named_children[0], depth + 1)
            return
        f = e.obj(u) or {}
        for k in ("function", "function_declarations", "of_tool", "of_function"):
            if k in f:
                collect(f[k][0], f[k][1], depth + 1)
                return
        if u.type in ("composite_literal", "literal_value"):
            decls.append((e, u, f))
    collect(tev, tnode)
    if len(decls) != 1:
        return None
    if not forced:      # one tool, and the code reads the call back (a tool call, tool use or function call)
        fn = _fn_of(call)
        after = _t(fn)[call.end_byte - fn.start_byte:] if fn is not None else ""
        if not re.search(r"ToolCalls|ToolUse|tool_use|FunctionCall", after):
            return None
    e, u, f = decls[0]
    for k in ("parameters", "input_schema", "parameters_json_schema"):
        if k in f:
            return _plain_schema(f[k][0], f[k][1])
    return None


def _request(ev: Ev, call, api: str, how: str, obj, args) -> dict | None:
    """The request a sending call makes, read in `ev`."""
    if api in ("bedrock_converse", "bedrock_invoke", "embeddings") or how in ("eino", "eino_adk"):
        return _request_more(ev, call, api, how, obj, args)
    fields = ev.obj(obj) if obj is not None and api != "gemini_model" and how != "langchain" else None
    fields = dict(fields or {})
    if how == "langchain":
        fields.update(_lc_options(ev, args[2:]))
    for a in args[2:] if how == "sdk" else []:    # request options: option.WithJSONSet("key", v), option.WithHeader...
        u = _strip(a)
        if u is not None and u.type == "call_expression" and _callee(u).endswith("WithJSONSet") and len(_args(u)) == 2:
            k = P.text_of(ev.text(_args(u)[0]))
            if k:
                fields[_snake(k.split(".")[0])] = (ev, _args(u)[1])
        if "cache_control" in _t(a) or "CacheControl" in _t(a):
            ev.cache_control = True
    model_node = None
    if api == "gemini_model":       # model := client.GenerativeModel(name); model.SetMaxOutputTokens(n); model.SystemInstruction = ...
        var = _chain(call.child_by_field_name("function"))[0]
        g = _strip(obj)
        model_node = _args(g)[0] if g is not None and _args(g) else None
        fields = ev.field_sets(var, 0)
        body = ev.fn.child_by_field_name("body") if ev.fn is not None else None
        for c in _walk(body) if body is not None else []:
            if c.type == "call_expression" and c.start_byte < ev.pos and _callee(c).startswith(var + ".Set") and _args(c):
                fields[_snake(_callee(c)[len(var) + 4:])] = (ev.at(c.start_byte), _args(c)[0])
        api = "gemini"
    for sub in ("config", "generation_config", "options", "params"):
        if sub in fields:
            fev, fv = fields[sub]
            for k, v in (fev.obj(fv) or {}).items():
                fields.setdefault(k, v)
    msgs: list[P.Message] = []
    tools = fields.get("tools") or fields.get("functions")
    if tools is not None:
        msgs.append(P.Message("tools", tools[0].lits(tools[1])))
    if api == "gemini":
        if how == "sdk" and model_node is None and len(args) >= 2:
            model_node = args[1]
        si = fields.get("system_instruction")
        if si is not None:
            sm = si[0].message(si[1])
            msgs.append(P.Message("system", [p for x in sm for p in x.parts]))
        if how == "sdk" and len(args) >= 3 and model_node is not None and api == "gemini" and obj is not None and len(args) > 3:
            msgs += ev.messages(args[2])
        elif how == "sdk" and len(args) >= 3 and len(args) <= 3:
            msgs += ev.messages(args[2])
        elif how == "sdk":
            for a in args[1:]:
                msgs += [P.Message("user", ev._content(a))]
        elif "contents" in fields:
            msgs += fields["contents"][0].messages(fields["contents"][1])
    elif api == "anthropic":
        if "system" in fields:
            msgs.append(P.Message("system", fields["system"][0]._content(fields["system"][1])))
        if "messages" in fields:
            msgs += fields["messages"][0].messages(fields["messages"][1])
    elif api == "openai_responses":
        if "instructions" in fields:
            msgs.append(P.Message("system", fields["instructions"][0].text(fields["instructions"][1])))
        if "input" in fields:
            iev, iv = fields["input"]
            sub = iev.obj(iv) or {}
            if "of_string" in sub:
                msgs.append(P.Message("user", sub["of_string"][0].text(sub["of_string"][1])))
            elif "of_input_item_list" in sub:
                msgs += sub["of_input_item_list"][0].messages(sub["of_input_item_list"][1])
            else:
                u = _strip(iv)
                msgs += [P.Message("user", iev.text(iv))] if u is not None and u.type in ("interpreted_string_literal", "raw_string_literal", "binary_expression") \
                    else iev.messages(iv)
    elif how == "langchain":
        msgs += ev.messages(obj) if obj is not None else [P.Message("user", ev.text(args[1]))] if len(args) > 1 else []
    else:
        if "messages" in fields:
            msgs += fields["messages"][0].messages(fields["messages"][1])
        elif "input" in fields and api == "openai_chat":       # Bifrost's chat request: Input is the message list
            msgs += fields["input"][0].messages(fields["input"][1])
        elif "prompt" in fields:
            msgs.append(P.Message("user", fields["prompt"][0].text(fields["prompt"][1])))
    if model_node is None and "model" in fields:
        model_ev, model_node = fields["model"]
    else:
        model_ev = ev
    model = ""
    if model_node is not None:
        mp = model_ev.text(model_node, model=True)
        model = P.text_of(mp) if mp and P.static(mp) else ""
    if not model and api == "gemini" and how == "http":
        mm = GEMINI_URL_MODEL.search(_url_text(ev, args[0])) if args and args[0] is not None else None
        model = mm.group(1) if mm else ""
    cap_key = next((k for k in CAP_KEYS if k in fields), "")
    cap = fields[cap_key][0].int_of(fields[cap_key][1]) if cap_key else None
    struct = [k for k in STRUCT_KEYS if k in fields]
    rmt = fields.get("response_mime_type")
    if rmt is not None and "json" in (P.text_of(rmt[0].text(rmt[1])) + _t(rmt[1])).lower():
        struct.append("response_mime_type")
    f = _t(call.child_by_field_name("function"))
    stream = bool(re.search(r"Stream\w*$", f)) or "streaming_func" in fields or ("stream" in fields and P.text_of(fields["stream"][0].text(fields["stream"][1])) == "true")
    tkeys = [k for k in THINK_KEYS if k in fields]
    thinking = [k for k in tkeys if not THINK_OFF.search(_t(fields[k][1])) and not THINK_OFF.search(P.text_of(fields[k][0].text(fields[k][1])))]
    if "cache_control" in fields or any("cache_control" in _t(v[1]) or "CacheControl" in _t(v[1]) for v in fields.values()):
        ev.cache_control = True
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key), "structured": struct,
            "stream": stream, "thinking": thinking, "thinking_off": bool(tkeys) and not thinking, "schema": _tool_schema(ev, call, fields),
            "cache_control": ev.cache_control, "api": api}


def _req(msgs, model="", cap=None, cap_key="", struct=(), stream=False, thinking=(), cache=False, api="openai_chat", **kw) -> dict:
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key), "structured": list(struct),
            "stream": stream, "thinking": list(thinking), "thinking_off": False, "schema": None, "cache_control": cache, "api": api, **kw}


def _model_of(ev: Ev, n) -> str:
    if n is None:
        return ""
    mp = ev.text(n, model=True)
    return P.text_of(mp) if mp and P.static(mp) else ""


def _request_more(ev: Ev, call, api: str, how: str, obj, args) -> dict | None:
    """Bedrock Runtime (Converse, InvokeModel), Gemini EmbedContent, eino chat models and ADK runners."""
    fn_text = _t(call.child_by_field_name("function"))
    stream = bool(re.search(r"Stream\w*$", fn_text))
    if api == "embeddings":         # genai: Models.EmbedContent(ctx, model, contents, cfg)
        return _req([P.Message("user", ev._content(args[2]))] if len(args) > 2 else [], _model_of(ev, args[1] if len(args) > 1 else None),
                    api="embeddings", output="media", embedding=True)
    if how == "eino_adk":           # the agent's model is built elsewhere: an agent loop, streamed when the runner says so
        cfg = ev.obj(_args(_strip(obj))[1]) if _args(_strip(obj)) and len(_args(_strip(obj))) > 1 else None
        st = cfg.get("enable_streaming") if cfg else None
        msgs = ev.messages(args[1]) if _callee(call).endswith("Run") else [P.Message("user", ev.text(args[1]))]
        return _req(msgs, stream=bool(st and _t(st[1]) == "true"))
    if how == "eino":               # cm.Generate(ctx, msgs, model.WithMaxTokens(n), ...): the options set this request
        fields = _lc_options(ev, args[2:])
        cap = fields["max_tokens"][0].int_of(fields["max_tokens"][1]) if "max_tokens" in fields else None
        return _req(ev.messages(args[1]), _model_of(*fields["model"]) if "model" in fields else "", cap,
                    "max_tokens" if "max_tokens" in fields else "", [k for k in ("tools", "tool_choice") if k in fields], stream,
                    cache="CacheControl" in _t(call) or "Breakpoint" in _t(call))
    fields = dict(ev.obj(obj) or {})
    model = _model_of(*fields["model_id"]) if "model_id" in fields else ""
    if api == "bedrock_converse":
        inf = fields.get("inference_config")
        sub = (inf[0].obj(inf[1]) or {}) if inf is not None else {}
        cap = sub["max_tokens"][0].int_of(sub["max_tokens"][1]) if "max_tokens" in sub else None
        msgs: list[P.Message] = []
        if "system" in fields:
            msgs.append(P.Message("system", fields["system"][0]._content(fields["system"][1])))
        if "messages" in fields:
            msgs += fields["messages"][0].messages(fields["messages"][1])
        tc = fields.get("tool_config")
        struct = [("tool_choice" if "ToolChoice" in _t(tc[1]) else "tools")] if tc is not None else []
        extra = fields.get("additional_model_request_fields")
        think = ["thinking"] if extra is not None and re.search(r"(?i)thinking|reasoning", _t(extra[1])) else []
        cache = any("CachePoint" in _t(v[1]) for v in fields.values())
        return _req(msgs, model, cap, "max_tokens" if "max_tokens" in sub else "", struct, stream, think, cache, provider="aws-bedrock")
    # InvokeModel: the body is the provider's own JSON, read by its shape
    body = fields.get("body")
    pay = _payload(body[0], body[1]) if body is not None else None
    keys = set(body[0].obj(pay) or {}) if pay is not None else set()
    if "messages" in keys and keys & {"anthropic_version", "max_tokens", "system"}:
        r = _request(body[0], call, "anthropic", "bedrock_body", pay, [None, pay])
        if r is not None:
            # a client shared with embeddings may hold an embedding model's id as its default: not this request's model
            r.update(model=(model if not re.search(r"(?i)embed", model) else "") or r["model"], stream=stream, provider="aws-bedrock")
        return r
    if keys & INVOKE_EMBED or not keys and re.search(r"(?i)embed", model):
        bf = body[0].obj(pay) or {} if pay is not None else {}
        k = next((k for k in ("input_text", "texts", "input") if k in bf), "")
        return _req([P.Message("user", bf[k][0]._content(bf[k][1]))] if k else [], model, api="embeddings", provider="aws-bedrock", output="media", embedding=True)
    if keys & INVOKE_IMAGE or not keys and re.search(r"(?i)image|stability|canvas|sd3|titan-image", model):
        return _req([], model, api="images", provider="aws-bedrock", output="media")
    return None


# --- what the code does with the reply --------------------------------------------------------------------------------

def _target_of(call) -> str:
    """The name the reply is assigned to (`resp, err := client.X(...)`)."""
    p = call.parent
    while p is not None and p.type in ("parenthesized_expression",):
        p = p.parent
    if p is not None and p.type == "expression_list":
        st = p.parent
        if st is not None and st.type in ("short_var_declaration", "assignment_statement"):
            left = st.child_by_field_name("left")
            ls = left.named_children if left is not None else []
            return _t(ls[0]) if ls and ls[0].type == "identifier" and _t(ls[0]) != "_" else ""
    return ""


def _text_names(fn, start: int, seeds: set[str]) -> set[str]:
    """Names that hold the reply's text after `start`: the reply itself, then names set from an expression that reads it
    (also a range over it: `for _, block := range resp.Content`)."""
    names = {x for x in seeds if x}
    body = fn.child_by_field_name("body") if fn is not None else None
    if body is None:
        return names
    stmts = [n for n in _walk(body) if n.type in ("short_var_declaration", "assignment_statement", "range_clause") and n.start_byte >= start]
    for _ in range(4):
        grew = False
        for st in stmts:
            rt = _t(st.child_by_field_name("right"))
            if not any(re.search(rf"\b{re.escape(x)}\b", rt) for x in names):
                continue
            for lh in (st.child_by_field_name("left").named_children if st.child_by_field_name("left") is not None else []):
                if lh.type == "identifier" and _t(lh) not in names and _t(lh) not in ("_", "err"):
                    names.add(_t(lh))
                    grew = True
        if not grew:
            break
    return names


def _gives_up(block) -> bool:
    """A branch that gives up: returns a non-nil error, panics or exits; or retries (`continue`) in a loop that ends in an
    error once the retries run out."""
    for x in _walk(block) if block is not None else []:
        if x.type == "return_statement":
            vals = x.named_children[0].named_children if x.named_children and x.named_children[0].type == "expression_list" else x.named_children
            if vals and _t(vals[-1]) != "nil":
                return True
        if x.type == "call_expression" and re.match(r"^(panic|log\.Fatal\w*|os\.Exit|\w+\.Fatal\w*)$", _callee(x)):
            return True
        if x.type == "continue_statement":
            loop = next((a for a in _ancestors(x) if a.type == "for_statement"), None)
            nxt = loop.next_named_sibling if loop is not None else None
            for _ in range(3):
                if nxt is None:
                    break
                if nxt.type == "return_statement" or nxt.type == "if_statement":
                    if _gives_up(nxt if nxt.type == "return_statement" else nxt.child_by_field_name("consequence")):
                        return True
                nxt = nxt.next_named_sibling
    return False


def _parse_calls(m: Mod, fn, start: int, names: set[str]):
    """Calls after `start` that parse the reply's text: json.Unmarshal, or a repository helper that unmarshals it."""
    body = fn.child_by_field_name("body") if fn is not None else None
    for c in _walk(body) if body is not None else []:
        if c.type != "call_expression" or c.start_byte < start:
            continue
        cal, args = _callee(c), _args(c)
        if not args:
            continue
        reads = any(re.search(rf"\b{re.escape(x)}\b", _t(a)) for a in args for x in names) or any(TEXT_USE.search(_t(a)) for a in args)
        if not reads:
            continue
        if re.search(r"(^|\.)Unmarshal$", cal):
            if TEXT_USE.search(_t(args[0])) or any(re.search(rf"\b{re.escape(x)}\b", _t(args[0])) for x in names):
                yield c
            continue
        if re.search(r"(?i)json|parse|unmarshal|decode|extract", cal):
            ev = Ev(m, fn, c.start_byte)
            tgt = ev.target(c)
            if tgt is not None:     # a helper of the repository named for parsing, handed the reply's text
                yield c


def _envelope(fn, c, names: set[str]) -> bool:
    """The parse reads the HTTP body itself (`json.Unmarshal(raw, &resp)`), not the reply's text taken out of it: a reply cut
    at its limit still comes in a whole JSON envelope, so that parse does not fail on a cut."""
    args = _args(c)
    a0 = re.sub(r"^(\[\]byte|string)\((.*)\)$", r"\2", _t(args[0]).strip()) if args else ""
    if not re.fullmatch(r"\w+", a0) or a0 not in names or TEXT_USE.search(a0):
        return False
    body = _t(fn) if fn is not None else ""
    return not any(TEXT_USE.search(r) for r in re.findall(rf"(?m)\b{re.escape(a0)}\b[^=\n]*:?=\s*(.+)$", body))


def _on_cut(m: Mod, fn, start: int, names: set[str], raw: bool = False) -> str:
    """`fails`: a parse of the reply whose failure gives up; `default`: a parse whose failure is ignored or goes on. `raw`:
    the reply is an HTTP body, whose own parse is the envelope's."""
    worst = ""
    for c in _parse_calls(m, fn, start, names):
        if raw and _envelope(fn, c, names):
            continue
        bad = _bad(c)
        if bad == "fails":
            return bad
        worst = worst or bad
    return worst


def _bad(c) -> str:
    """What a failed parse at the call `c` does: `fails` (gives up), `default` (ignored or goes on), '' when not read."""
    st = next((a for a in _ancestors(c) if a.type in ("if_statement", "short_var_declaration", "assignment_statement", "expression_statement",
                                                      "return_statement", "var_declaration")), None)
    if st is None:
        return ""
    if st.type == "return_statement":
        return "fails"
    if st.parent is not None and st.parent.type == "if_statement" and st.parent.child_by_field_name("initializer") == st:
        st = st.parent      # if err := json.Unmarshal(...); err != nil {...}
    if st.type == "if_statement":
        blocks = [st.child_by_field_name("consequence")]
    else:
        left = st.child_by_field_name("left")
        got = [_t(x) for x in (left.named_children if left is not None else []) if _t(x) != "_"] or ["err"]
        blocks, nxt = [], st.next_named_sibling
        for _ in range(4):
            if nxt is None:
                break
            if nxt.type == "if_statement" and any(re.search(rf"\b{re.escape(g)}\b", _t(nxt.child_by_field_name("condition"))) for g in got):
                blocks.append(nxt.child_by_field_name("consequence"))
                if nxt.child_by_field_name("alternative") is not None:
                    blocks.append(nxt.child_by_field_name("alternative"))
                break
            nxt = nxt.next_named_sibling
    if any(_gives_up(b) for b in blocks):
        return "fails"
    return "default"


def _unmarshals(m: Mod, fn, hops: int = 2) -> bool:
    """A helper that unmarshals JSON: in its body, or in a function of the same package it calls (`Parse[T]` calling
    `tryDirectParse[T]` calling json.Unmarshal), up to `hops` calls down."""
    if fn is None:
        return False
    if re.search(r"\bUnmarshal\(|json\.NewDecoder\(", _t(fn)):
        return True
    if hops <= 0:
        return False
    seen = set()
    for c in _walk(fn):
        if c.type == "call_expression":
            f = c.child_by_field_name("function")
        elif c.type == "type_conversion_expression":        # `tryParse[T](text)` reads as a conversion to a generic type
            f = c.child_by_field_name("type")
        else:
            continue
        if f is not None and f.type in ("index_expression", "generic_type"):
            f = f.child_by_field_name("operand") or f.child_by_field_name("type")
        if f is None or f.type not in ("identifier", "type_identifier") or _t(f) in seen:
            continue
        seen.add(_t(f))
        got = m.repo.func(m.dir, _t(f)) or ((m, m.funcs[_t(f)][0]) if m.funcs.get(_t(f)) else None)
        if got is not None and got[1] is not fn and _unmarshals(got[0], got[1], hops - 1):
            return True
    return False


def _json_text(m: Mod, fn, start: int, names: set[str]) -> dict | None:
    """The first parse of the reply's text as JSON after `start` (json.Unmarshal, or a helper of the repository that
    unmarshals it): where, and what it reads (jsontext.info); None when there is none."""
    for c in _parse_calls(m, fn, start, names):
        cal, args = _callee(c), _args(c)
        if not J.is_json_call(cal):
            tgt = Ev(m, fn, c.start_byte).target(c)
            if tgt is None or not _unmarshals(tgt[0].m, tgt[0].fn):
                continue
        before = m.b[(fn.start_byte if fn is not None else 0):c.start_byte].decode("utf-8", "replace")
        got = J.info(m.rel, c.start_point[0] + 1, _t(args[0]), before, "", cal)
        if got is not None:
            return got
    return None


def _outer_target(fn, target: str) -> str:
    """In a function literal (a retry closure), the outer variable the reply is handed to: `response = resp`."""
    if fn is None or fn.type != "func_literal" or not target:
        return ""
    body = fn.child_by_field_name("body")
    for st in _walk(body) if body is not None else []:
        if st.type == "assignment_statement" and _t(st.child_by_field_name("operator")) == "=" and _t(st.child_by_field_name("right")) == target:
            lh = st.child_by_field_name("left").named_children
            if len(lh) == 1 and lh[0].type == "identifier":
                return _t(lh[0])
    return ""


def _usage(m: Mod, fn, call, raw: bool = False) -> dict:
    target = _target_of(call)
    outer = _outer_target(fn, target)
    if outer:       # the reply leaves the closure: read what the enclosing function does with it
        efn = _fn_of(fn)
        u = _usage_at(m, efn, fn.end_byte, outer, False, raw)
        u["finish_checked"] = u["finish_checked"] or P.finish_checked(_t(fn), FINISH)
        return u
    ret_stmt = next((a for a in _ancestors(call) if a.type in ("return_statement",) + FN_TYPES), None)
    return _usage_at(m, fn, call.end_byte, target, ret_stmt is not None and ret_stmt.type == "return_statement", raw)


def _usage_at(m: Mod, fn, start: int, target: str, ret: bool, raw: bool = False) -> dict:
    body = _t(fn) if fn is not None else ""
    after = m.b[start:(fn.end_byte if fn is not None else len(m.b))].decode("utf-8", "replace")
    names = _text_names(fn, start, {target})
    rets = [r for r in _walk(fn) if r.type == "return_statement" and _fn_of(r) == fn and r.start_byte > start] if fn is not None else []
    returns_text = body_back = False
    for r in rets:
        rt = _t(r)
        if raw and not TEXT_USE.search(rt):     # the HTTP body handed back as it came (`return raw, nil`)
            body_back = body_back or any(re.search(rf"\b{re.escape(x)}\b", rt) and
                                         not any(TEXT_USE.search(v) for v in re.findall(rf"(?m)\b{re.escape(x)}\b[^=\n]*:?=\s*(.+)$", body))
                                         for x in names - {target})
        if target and (re.search(rf"(^return|[,(:]|&\w+\{{[^}}]*)\s*{re.escape(target)}\s*([,)}}]|$)", rt, re.M) or FINISH.search(rt)):
            ret = True
        if any(re.search(rf"\b{re.escape(x)}\b", rt) for x in names - {target}) or target and TEXT_USE.search(rt) and target in rt:
            returns_text = True
        for rid in set(re.findall(r"\b([A-Za-z_]\w*)\b", rt[6:])) - {"nil", "err", "true", "false"} - names - {target}:
            # the text stored in a field of the value handed back (`result.Text = msg.Content; return result, nil`)
            for st in re.findall(rf"(?m)^\s*{re.escape(rid)}\.\w+\s*=\s*(.+)$", after):
                if TEXT_USE.search(st) or any(re.search(rf"\b{re.escape(x)}\b", st) for x in names):
                    returns_text = True
    text_used = bool(TEXT_USE.search(after)) or any(re.search(rf"\b{re.escape(x)}\b", after) for x in names - {target})
    cut = _on_cut(m, fn, start, names, raw)
    return {"finish_checked": P.finish_checked(body, FINISH), "text_used": text_used, "parsed": bool(re.search(r"Unmarshal\(", after)),
            "returns_reply": ret, "returns_text": returns_text and not ret and not cut, "reply_name": target, "on_cut": cut,
            "json": _json_text(m, fn, start, names), "returns_body": body_back}


def _caller_usage(m: Mod, fn, call, raw: bool = False) -> dict:
    """A wrapper that hands back the reply or its text: what its caller does with the value it gets (the value itself may
    be the text)."""
    u = _usage(m, fn, call, raw)
    target = _outer_target(fn, u["reply_name"]) or u["reply_name"]
    efn = _fn_of(fn) if target != u["reply_name"] else fn
    if target and efn is not None:
        after = m.b[call.end_byte:efn.end_byte].decode("utf-8", "replace")
        u["text_used"] = u["text_used"] or bool(re.search(rf"\b{re.escape(target)}\b", after))
    return u


# --- sites ------------------------------------------------------------------------------------------------------------

def _site(m: Mod, fn, call, req: dict, how: str, ev: Ev, via: dict | None = None, at=None) -> dict:
    node = at or call
    line = node.start_point[0] + 1
    lines = m.src.splitlines()
    code = (lines[line - 1] if line - 1 < len(lines) else "").strip()[:200]
    api = req["api"]
    provider = req.get("provider") or ("anthropic" if api == "anthropic" or "claude" in (req.get("model") or "") else
                                       "google" if api in ("gemini", "embeddings") and how == "sdk" else "openai-compatible")
    usage = (_usage(m, fn, call, how == "http") if via is None else (via.get("usage") or {}))
    return {"file": m.rel, "line": line, "end_line": node.end_point[0] + 1, "language": "go", "runtime": "go", "symbol": _symbol(fn),
            "function": _fn_name(fn), "text": f"{code}|{via.get('file') if via else ''}", "code": code, "api": api, "provider": provider, "how": how,
            "model": req["model"], "cap": req["cap"], "cap_key": req["cap_key"], "cap_given": req["cap_given"], "structured": req["structured"],
            "stream": req["stream"], "thinking": req["thinking"], "thinking_off": req.get("thinking_off", False), "cache_control": req["cache_control"],
            "usage": usage, "parts": P.describe(req["msgs"]), "_msgs": req["msgs"], "_schema": req.get("schema"), "params_used": sorted(ev.used),
            **({"via": {k: v for k, v in via.items() if k != "usage"}} if via else {}),
            **{k: req[k] for k in ("output", "embedding") if req.get(k)}}


def _send_line(fn, call, how: str):
    """An HTTP request is sent where `Do(req)` is called on the request built here."""
    if how != "http":
        return call
    target = _target_of(call)
    if not target or fn is None:
        return call
    for c in _walk(fn):
        if c.type == "call_expression" and c.start_byte > call.end_byte and _callee(c).endswith(".Do") and _args(c) and _t(_args(c)[0]) == target:
            return c
    return call


def _follow(ev: Ev, req: dict) -> bool:
    """The request reads the named function's own parameters (prompt, messages, model, limit, the object), not only its
    context."""
    top = ev.fn if ev.fn is None or ev.fn.type in FN_DECL else _top_fn(ev.fn)
    own = {n for n, ty in _params(top) if not ty.endswith("context.Context")} if top is not None else set()
    return bool(ev.used & own)


def _ev_in(m: Mod, fn, pos: int, bind: dict, steps: list) -> Ev:
    """An Ev for `fn` whose named function's parameters are bound (through closures down to `fn`)."""
    if fn is not None and fn.type == "func_literal":
        return Ev(m, fn, pos, None, steps, 0, outer=_ev_in(m, _fn_of(fn), fn.start_byte, bind, steps))
    return Ev(m, fn, pos, bind, steps, 0)


def go_sites(root: Path, files: list[str], max_callers: int = 50) -> list[dict]:
    files = [f for f in files if f.endswith(".go") and not f.endswith("_test.go") and not re.search(r"(^|/)(vendor|testdata)/", f)]
    repo = Repo(root, files)
    out, wrappers, seeds = [], [], []
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for call in _walk(m.tree.root_node):
            if call.type != "call_expression":
                continue
            try:
                fn = _fn_of(call)
                ev = Ev(m, fn, call.start_byte)
                got = _api(m, ev, call)
                if not got:
                    if fn is not None and _fn_name(fn if fn.type in FN_DECL else _top_fn(fn) or fn) and _post_helper(ev, call):
                        # a POST helper of the repository whose URL, body or method its callers hand in: read at each call
                        send = _send_line(fn, call, "http")
                        wrappers.append(_W(m, fn, call, None, "http", None, None, send, {"usage": _usage(m, fn, send, True)}, None))
                    continue
                api, how, obj, args = got
                req = _request(ev, call, api, how, obj, args)
                if req is None:
                    continue
                send = _send_line(fn, call, how)
                site = _site(m, fn, send, req, how, ev)
                out.append(site)
                seeds.append((m, fn, send, site))
                if fn is not None and _fn_name(fn) and _follow(ev, req):
                    wrappers.append(_W(m, fn, call, api, how, obj, args, send, site, None))
            except RecursionError:
                continue
    for _ in range(MAX_HOPS):
        relays: list = []
        out += _callers(repo, files, wrappers, max_callers, relays)
        wrappers = relays
        if not wrappers:
            break
    try:
        _far(repo, files, seeds)
    except RecursionError:
        pass
    return out


# --- a reply handed back further than the hops: replyflow -----------------------------------------------------------

NOT_VALUE = re.compile(r"^(fmt\.Errorf|errors\.\w+|\w+\.Wrap\w*|json\.Marshal\w*|len|cap)\s*\(|^&?\w*Error\s*\{")


def _far(repo: Repo, files: list[str], seeds: list) -> None:
    """Parses of a reply's text in functions that get it back through any number of calls (replyflow.follow): a function
    returns the reply when a value it returns is set from a request it sends or from a call of such a function (tied by
    package, receiver type, a constructor's declared type or an interface). Each parse found is put on the request sites
    it reads as `far_json` (jsontext.info, with function, on_bad and the call it reads at `src`)."""
    fns, sd = {}, {}
    for i, (m, fn, send, site) in enumerate(seeds):
        u = site.get("usage") or {}
        top = fn if fn is not None and fn.type in FN_DECL else _top_fn(fn)
        if top is None or not _fn_name(top) or not (u.get("returns_reply") or u.get("returns_text") or _reply_names(m, top, send)[1]):
            continue
        k = (m.rel, top.start_byte)
        fns[k] = (m, top)
        sd.setdefault(k, set()).add(i)
    if not sd:
        return
    texts = {rel: read_text(repo.root / rel) or "" for rel in files}
    calls_of: dict = {}
    nodes: dict = {}
    memo: dict = {}

    def calls_in(m):
        if m.rel not in calls_of:
            out = []
            for c in _walk(m.tree.root_node):
                if c.type == "call_expression":
                    f = c.child_by_field_name("function")
                    out.append((_t(f.child_by_field_name("field")) if f is not None and f.type == "selector_expression" else _t(f), c))
            calls_of[m.rel] = out
        return calls_of[m.rel]

    def callers(k):
        m0, f0 = fns[k]
        name = _fn_name(f0)
        out = []
        for rel in (r for r, txt in texts.items() if name + "(" in txt):      # gofmt writes no space before a call's "("
            m = repo.mod(rel)
            if m is None:
                continue
            for nm, call in calls_in(m):
                if nm != name:
                    continue
                top = _top_fn(call)
                if top is None or (m is m0 and top == f0) or not _ties(repo, m, call, m0, f0):
                    continue
                ck, cl = (m.rel, top.start_byte), (m.rel, call.start_byte)
                fns[ck], nodes[cl] = (m, top), (m, call)
                out.append((ck, cl))
        return out

    def flow(k, cl):
        if (k, cl) not in memo:
            m, top = fns[k]
            memo[(k, cl)] = _reply_names(m, top, nodes[cl][1])
        return memo[(k, cl)]

    def parses(k, cl):
        m, top = fns[k]
        names, _ = flow(k, cl)
        got = _far_parse(m, top, nodes[cl][1], names)
        return [got] if got else []

    for p in RF.follow(sd, callers, lambda k, cl: flow(k, cl)[1], parses):
        for i in p.pop("requests"):
            site = seeds[i][3]
            js = (site.get("usage") or {}).get("json") or {}
            if (js.get("file"), js.get("line")) != (p["file"], p["line"]):
                site.setdefault("far_json", []).append(p)


def _mentions(text: str, names: dict) -> bool:
    """`text` reads one of `names` (name -> None for the whole value, or the set of its fields that hold the reply)."""
    for n, flds in names.items():
        if flds is None:
            if re.search(rf"(?<![\w.]){re.escape(n)}\b", text):
                return True
        elif re.search(rf"(?<![\w.]){re.escape(n)}\b(?!\s*\.)|(?<![\w.]){re.escape(n)}\.(" + "|".join(map(re.escape, flds)) + r")\b", text):
            return True
    return False


def _reply_names(m: Mod, top, call) -> tuple[dict, bool]:
    """The names that hold the value `call` returns in the function `top` (set from it, then from them, through locals,
    fields and multiple returns; not through error values or a marshal), and whether `top` returns one of them."""
    names: dict = {}
    rets = False

    def taint(lh):
        if lh.type == "identifier":
            if _t(lh) not in ("_", "err"):
                names[_t(lh)] = None
        elif lh.type == "selector_expression":
            op = lh.child_by_field_name("operand")
            if op is not None and op.type == "identifier":
                cur = names.get(_t(op), set())
                if cur is not None:
                    names[_t(op)] = cur | {_t(lh.child_by_field_name("field"))}
        elif lh.type == "index_expression":
            taint(lh.child_by_field_name("operand"))

    def assigns(st):
        """(left nodes, right nodes) of an assignment-like statement."""
        if st.type in ("short_var_declaration", "assignment_statement", "range_clause"):
            left, right = st.child_by_field_name("left"), st.child_by_field_name("right")
        elif st.type == "var_spec":
            left, right = None, st.child_by_field_name("value")
            return [c for c in st.children if c.type == "identifier"], (right.named_children if right is not None and right.type == "expression_list" else [right] if right is not None else [])
        else:
            return [], []
        ls = left.named_children if left is not None and left.type == "expression_list" else [left] if left is not None else []
        rs = right.named_children if right is not None and right.type == "expression_list" else [right] if right is not None else []
        return ls, rs

    st = next((a for a in _ancestors(call) if a.type in ("short_var_declaration", "assignment_statement", "var_spec", "return_statement",
                                                          "expression_statement", "range_clause") + FN_TYPES), None)
    if st is None or st.type in FN_TYPES or st.type == "expression_statement":
        return names, False
    if st.type == "return_statement":
        return names, _fn_of(st) == top
    ls, rs = assigns(st)
    for i, lh in enumerate(ls):
        if len(rs) == len(ls) and not (rs[i].start_byte <= call.start_byte < rs[i].end_byte):
            continue
        taint(lh)
    body = top.child_by_field_name("body")
    stmts = [n for n in _walk(body) if n.type in ("short_var_declaration", "assignment_statement", "var_spec", "range_clause")
             and n.start_byte > call.end_byte] if body is not None else []
    outs = [c for c in _walk(body) if c.type == "call_expression" and c.start_byte > call.end_byte and
            re.search(r"(^|\.)(Unmarshal|Decode)$", _callee(c))] if body is not None else []
    for _ in range(8):
        before = {k: (None if v is None else set(v)) for k, v in names.items()}
        for s2 in stmts:
            ls, rs = assigns(s2)
            for i, lh in enumerate(ls):
                rhs = [rs[i]] if len(rs) == len(ls) else rs
                if any(_mentions(_t(r), names) and not NOT_VALUE.search(_t(r)) for r in rhs if r is not None):
                    taint(lh)
        for c in outs:      # json.Unmarshal(raw, &out), json.NewDecoder(resp.Body).Decode(&out): the value lands in `out`
            args = _args(c)
            src = _t(c.child_by_field_name("function")) + " " + " ".join(_t(a) for a in args[:-1])
            if args and _mentions(src, names):
                last = args[-1]
                taint(last.named_children[0] if last.type == "unary_expression" and last.named_children else last)
        if names == before:
            break
    if not names:
        return names, False
    res = top.child_by_field_name("result")
    rtypes = [_t(c.child_by_field_name("type")) for c in res.named_children if c.type == "parameter_declaration"] \
        if res is not None and res.type == "parameter_list" else [_t(res)] if res is not None else []
    named = [_t(x) for c in (res.named_children if res is not None and res.type == "parameter_list" else [])
             for x in c.children if x.type == "identifier"]
    for r in _walk(body) if body is not None else []:
        if r.type != "return_statement" or r.end_byte <= call.end_byte or _fn_of(r) != top:     # `return retry(func() {...})` too
            continue
        vals = r.named_children[0].named_children if r.named_children and r.named_children[0].type == "expression_list" else r.named_children
        if not vals and any(n in names for n in named):
            rets = True
        for i, v in enumerate(vals):
            if i < len(rtypes) and rtypes[i] == "error" or NOT_VALUE.search(_t(v)):
                continue
            if _mentions(_t(v), names):
                rets = True
    return names, rets


def _far_parse(m: Mod, top, call, names: dict) -> dict | None:
    """The first parse as JSON (json.Unmarshal, a JSON reader, or a helper of the repository named for parsing that
    unmarshals) of a value named in `names` after `call`, as jsontext.info with function, on_bad and src; None if none."""
    if not names:
        return None
    body = top.child_by_field_name("body")
    for c in _walk(body) if body is not None else []:
        if c.type != "call_expression" or c.start_byte < call.end_byte:
            continue
        cal, args = _callee(c), _args(c)
        if not args:
            continue
        if re.search(r"(^|\.)Unmarshal$", cal):
            arg = args[0]
        else:
            arg = next((a for a in args if _mentions(_t(a), names)), None)
            if arg is None or not (J.is_json_call(cal) or re.search(r"(?i)json|parse|unmarshal|decode|extract", cal)):
                continue
            if not J.is_json_call(cal):
                tgt = Ev(m, _fn_of(c), c.start_byte).target(c)
                if tgt is None or not _unmarshals(tgt[0].m, tgt[0].fn):
                    continue
        if not _mentions(_t(arg), names):
            continue
        before = m.b[top.start_byte:c.start_byte].decode("utf-8", "replace")
        got = J.info(m.rel, c.start_point[0] + 1, _t(arg), before, "", cal)
        if got is None:
            continue
        return {**got, "function": _fn_name(top), "symbol": _symbol(top), "on_bad": _bad(c),
                "src": {"file": m.rel, "line": call.start_point[0] + 1}}
    return None


class _W:
    def __init__(self, m, fn, call, api, how, obj, args, send, site, nxt):
        self.m, self.fn, self.call, self.api, self.how, self.obj, self.args, self.send, self.site, self.next = \
            m, fn, call, api, how, obj, args, send, site, nxt


def _through(cev: Ev, call, w: _W):
    """The request a call of a wrapper sends: its arguments bound to the wrapper's parameters, hop by hop to the sender."""
    top = w.fn if w.fn.type in FN_DECL else _top_fn(w.fn)
    ev = _ev_in(w.m, w.fn, w.call.start_byte, _bind_args(cev, call, top), cev.steps)
    if not _reachable(ev, w.call):
        return None, w
    if w.next is not None:
        return _through(ev, w.call, w.next)
    if w.api is None:       # a POST helper: whether it sends a model request depends on what the caller hands in
        got = _api(w.m, ev, w.call)
        if not got:
            return None, w
        api, how, obj, args = got
        return _request(ev, w.call, api, how, obj, args), w
    return _request(ev, w.call, w.api, w.how, w.obj, w.args), w


def _post_helper(ev: Ev, call) -> bool:
    """`http.NewRequest[WithContext](ctx, method, url, body)` (or `client.Post(url, type, body)`) in a function whose
    parameters give the method, the URL or the body: a helper the repository sends its POSTs through."""
    f = call.child_by_field_name("function")
    ch = _chain(f) if f is not None and f.type == "selector_expression" else []
    args = _args(call)
    if ch[:1] == ["http"] and ch[-1:] in (["NewRequest"], ["NewRequestWithContext"]):
        a = args[1:] if ch[-1] == "NewRequestWithContext" else args
        if len(a) < 3:
            return False
        method, url, body = a[0], a[1], a[2]
    elif ch[-1:] == ["Post"] and len(args) >= 3:
        method, url, body = None, args[0], args[2]
    else:
        return False
    top = ev.fn if ev.fn is None or ev.fn.type in FN_DECL else _top_fn(ev.fn)
    own = {n for n, ty in _params(top) if not ty.endswith("context.Context")} if top is not None else set()
    if not own or method is not None and not re.search(r"POST|MethodPost", _t(method)) and _t(method) not in own:
        return False

    def names(n, depth=0):
        out = {_t(x) for x in _walk(n) if x.type == "identifier"}
        if depth < 2:
            for x in list(out):
                lk = ev.lookup(x)
                if lk is not None and lk[0] == "local":
                    for w in lk[1]:
                        if w[2] is not None:
                            out |= names(w[2], depth + 1)
        return out
    return bool((names(url) | names(body)) & own)


def _reachable(ev: Ev, call) -> bool:
    """False when the call sits in a branch of `if flag` / `if !flag` and the caller passes the other value for `flag`."""
    for a in _ancestors(call):
        if a.type in FN_TYPES:
            break
        if a.type != "if_statement":
            continue
        cond = a.child_by_field_name("condition")
        mm = re.match(r"^(!?)\s*(\w+)$", _t(cond)) if cond is not None else None
        if not mm or mm.group(2) not in ev.bind:
            continue
        v = P.text_of(ev.text(cond.named_children[-1] if mm.group(1) else cond))
        if v not in ("true", "false"):
            continue
        truth = (v == "true") != bool(mm.group(1))
        cons, alt = a.child_by_field_name("consequence"), a.child_by_field_name("alternative")
        if cons is not None and cons.start_byte <= call.start_byte < cons.end_byte and not truth:
            return False
        if alt is not None and alt.start_byte <= call.start_byte < alt.end_byte and truth:
            return False
    return True


def _tied(repo: Repo, m: Mod, call, w: _W) -> bool:
    return _ties(repo, m, call, w.m, w.fn if w.fn.type in FN_DECL else _top_fn(w.fn))


def _ties(repo: Repo, m: Mod, call, wm: Mod, wfn) -> bool:
    """The call in `m` calls the function or method `wfn` of `wm` (by package, receiver type or interface)."""
    f = call.child_by_field_name("function")
    wname = _fn_name(wfn)
    if f is None:
        return False
    if f.type == "identifier":
        return _t(f) == wname and wfn.type == "function_declaration" and m.dir == wm.dir
    if f.type != "selector_expression" or _t(f.child_by_field_name("field")) != wname:
        return False
    if not _arity_fits(call, wfn):
        return False        # another method of the same name (another interface's): it takes other arguments
    op = f.child_by_field_name("operand")
    if wfn.type == "function_declaration":
        return op is not None and op.type == "identifier" and _t(op) in m.imports and repo.dir_of(m.imports[_t(op)]) == wm.dir
    d, ty = _type_of(repo, m, _fn_of(call), op)
    if ty:      # by the receiver's type: the wrapper's own type, or an interface of the repository that declares the method
        return (d, ty) == (wm.dir, _recv_type(wfn)) or wname in repo.interface(d, ty)
    if op is not None and op.type == "identifier" and _t(op) in m.imports and _t(op) not in m.writes(_fn_of(call)) and \
            all(pn != _t(op) for pn, _ in _params(_top_fn(call))):
        return False        # `engine.Plan(...)`: a package's function, not a method
    return repo.method_count(wname) == 1


def _arity_fits(call, wfn) -> bool:
    """The call passes as many arguments as the function takes (any number from the fixed ones on, with a variadic last
    parameter; a spread `xs...` fits anything)."""
    args = _args(call)
    if any(_t(a).endswith("...") for a in args) or (call.child_by_field_name("arguments") is not None and
                                                    "..." in _t(call.child_by_field_name("arguments"))):
        return True
    ps = wfn.child_by_field_name("parameters") if wfn is not None else None
    if ps is None:
        return True
    variadic = any(p.type == "variadic_parameter_declaration" for p in ps.named_children)
    n = len([x for x in _params(wfn)])
    return len(args) >= n - 1 if variadic else len(args) == n


def _type_of(repo: Repo, m: Mod, fn, op) -> tuple[str, str]:
    """(package dir, type name) of a receiver expression: a parameter or the method's receiver, a field of it, or a local
    made by `&T{}` / `NewT(...)`."""
    if op is None or fn is None:
        return "", ""
    top = fn if fn.type in FN_DECL else _top_fn(fn)
    if op.type == "identifier":
        name = _t(op)
        if top is not None and top.type == "method_declaration":
            r = top.child_by_field_name("receiver")
            for c in r.named_children if r is not None else []:
                if c.type == "parameter_declaration" and any(_t(x) == name for x in c.children if x.type == "identifier"):
                    return repo.qualified(m.rel, _t(c.child_by_field_name("type")))
        for f2 in (fn, top):
            for pn, pt in _params(f2) if f2 is not None else []:
                if pn == name:
                    return repo.qualified(m.rel, pt)
            ws = m.writes(f2).get(name, []) if f2 is not None else []
            for op_, rhs, idx, st in ws:
                if st.type == "var_spec" and st.child_by_field_name("type") is not None:    # var p ai.Provider
                    return repo.qualified(m.rel, _t(st.child_by_field_name("type")))
                mm = re.match(r"^&?((?:\w+\.)?\w+)\s*\{", _t(rhs)) if rhs is not None else None
                if mm:
                    return repo.qualified(m.rel, mm.group(1))
                got = _result_type(repo, m, rhs, idx)      # `ag := agent.NewWithClient(...)`: the type it is declared to return
                if got[1]:
                    return got
                mm = re.match(r"^(?:(\w+)\.)?New(\w+)\(", _t(rhs)) if rhs is not None else None
                if mm:
                    return repo.qualified(m.rel, f"{mm.group(1)}.{mm.group(2)}" if mm.group(1) else mm.group(2))
        return "", ""
    if op.type == "selector_expression":
        d, base = _type_of(repo, m, fn, op.child_by_field_name("operand"))
        return repo.field_type(d, base, _t(op.child_by_field_name("field"))) if base else ("", "")
    if op.type in ("parenthesized_expression", "unary_expression") and op.named_children:     # (&Agent{...}).Once(...)
        return _type_of(repo, m, fn, op.named_children[-1])
    if op.type == "composite_literal" and op.child_by_field_name("type") is not None:
        return repo.qualified(m.rel, _t(op.child_by_field_name("type")))
    return "", ""


def _result_type(repo: Repo, m: Mod, rhs, idx: int) -> tuple[str, str]:
    """(package dir, type name) a call of a repository function is declared to return at position `idx` (not `error`)."""
    if rhs is None or rhs.type != "call_expression":
        return "", ""
    f = rhs.child_by_field_name("function")
    got = None
    if f is not None and f.type == "identifier":
        got = repo.func(m.dir, _t(f))
    elif f is not None and f.type == "selector_expression":
        op = f.child_by_field_name("operand")
        if op is not None and op.type == "identifier" and _t(op) in m.imports:
            d = repo.dir_of(m.imports[_t(op)])
            got = repo.func(d, _t(f.child_by_field_name("field"))) if d is not None else None
    if got is None:
        return "", ""
    res = got[1].child_by_field_name("result")
    if res is None:
        return "", ""
    tys = [_t(c.child_by_field_name("type")) for c in res.named_children if c.type == "parameter_declaration"] \
        if res.type == "parameter_list" else [_t(res)]
    ty = tys[idx] if idx < len(tys) else ""
    if not ty or not re.match(r"^[*\w.]+$", ty) or re.match(r"^\*?(error|string|bool|byte|rune|any|u?int\d*|float\d+)$", ty):
        return "", ""
    return repo.qualified(got[0].rel, ty)


def _callers(repo: Repo, files: list[str], wrappers: list, max_callers: int, relays: list) -> list[dict]:
    if not wrappers:
        return []
    names = {_fn_name(w.fn) for w in wrappers}
    rx = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\s*\(")
    out, count = [], {}
    for rel in files:
        src = read_text(repo.root / rel)
        if not src or not rx.search(src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for call in _walk(m.tree.root_node):
            if call.type != "call_expression":
                continue
            f = call.child_by_field_name("function")
            called = _t(f.child_by_field_name("field")) if f is not None and f.type == "selector_expression" else _t(f)
            if called not in names:
                continue
            fn = _fn_of(call)
            for w in wrappers:
                key = (w.m.rel, w.fn.start_byte)
                wtop = w.fn if w.fn.type in FN_DECL else _top_fn(w.fn)
                if _fn_name(w.fn) != called or count.get(key, 0) >= max_callers or (fn is not None and _top_fn(fn) == wtop):
                    continue
                if not _tied(repo, m, call, w):
                    continue
                cev = Ev(m, fn, call.start_byte)
                try:
                    req, sender = _through(cev, call, w)
                except RecursionError:
                    continue
                if req is None:
                    root = w
                    while root.next is not None:
                        root = root.next
                    top = _top_fn(fn) if fn is not None and fn.type not in FN_DECL else fn
                    own = {n for n, ty in _params(top) if not ty.endswith("context.Context")} if top is not None else set()
                    if root.api is None and fn is not None and _fn_name(top) and own & {_t(a) for a in _args(call)}:
                        # a POST helper's caller that hands its own parameters on (`postJSON(ctx, url, body)` ->
                        # `post(ctx, http.MethodPost, url, body)`): read at its callers
                        relays.append(_W(m, fn, call, None, "http", None, None, call, {"usage": _caller_usage(m, fn, call, True)}, w))
                    continue
                wu = w.site.get("usage") or {}
                raw = sender.how == "http" and bool(wu.get("returns_body"))      # the HTTP body comes back as it was read
                use = _caller_usage(m, fn, call, raw) if wu.get("returns_reply") or wu.get("returns_text") or not wu.get("text_used") else wu
                if wu.get("finish_checked") and not use.get("finish_checked"):
                    use = {**use, "finish_checked": True}       # why the reply stopped is checked on the way back to this caller
                via = {"file": sender.m.rel, "line": sender.send.start_point[0] + 1, "function": _fn_name(sender.fn), "usage": use}
                site = _site(m, fn, sender.send, req, sender.how, cev, via=via, at=call)
                site.update(file=m.rel, symbol=_symbol(fn), function=_fn_name(fn))
                if sender.how == "sdk" and req["stream"] is False and re.search(r"Stream", _t(sender.call.child_by_field_name("function"))):
                    site["stream"] = True
                out.append(site)
                count[key] = count.get(key, 0) + 1
                if fn is not None and _fn_name(fn) and _follow(cev, req):
                    relays.append(_W(m, fn, call, w.api, w.how, w.obj, w.args, call, {"usage": use, "params_used": sorted(cev.used)}, w))
    return out
