"""The llm kind's Java and Kotlin reader: model requests sent from the JVM, read into the same site shape as the other readers.

What it reads (tree-sitter, nothing runs):
- SDK calls: openai-java (`client.chat().completions().create[Streaming](params)`, `responses().create(params)`, also
  through a repository function that returns `...completions()`), anthropic-java (`client.messages().create(params)`, also
  under `beta()`), Google GenAI (`client.models.generateContent(model, contents, config)`), openai-kotlin
  (`openAI.chatCompletion(ChatCompletionRequest(...))`, `chatCompletions` streams), Spring AI (`chatClient.prompt()...
  .call().content()` / `.entity(..)` / `.chatResponse()`, `.stream()`; `chatModel.call(prompt)`), LangChain4j (`chat` /
  `generate` on a chat model built with `XxxChatModel.builder()` or held by a declared chat-model type; a method of an
  interface built by `AiServices`), and the older openai-gpt3-java / simple-openai / Azure OpenAI calls.
- HTTP: OkHttp `Request.Builder()...post(body)`, java.net.http `HttpRequest.newBuilder()...POST(..)`, Spring
  `WebClient`/`RestClient` `.post().uri(u).bodyValue(b)`, `RestTemplate.postForObject/postForEntity/exchange`, Ktor
  `client.post(url) { setBody(b) }`, to a model API's path or with a JSON body shaped like a model request.
- The request as the code builds it: builder chains (`.maxTokens(n)`, `.addUserMessage(x)`), a builder held in a variable
  and set later (`builder.maxCompletionTokens(n)` in an `if`), Kotlin named arguments and `apply { }` / DSL blocks,
  `Map.of` / `mapOf("k" to v)` / `JSONObject().put(..)` / `ObjectNode.put(..)` bodies, setters (`req.setMaxTokens(n)`),
  message lists (`List.of`, `listOf`, `add(..)`), message helpers (`SystemMessage.from(x)`, `ChatMessage(role = ...,
  content = ...)`), text from literals, text blocks, Kotlin templates, `+`, `String.format` / `.formatted`, StringBuilder
  appends, constants of the class or another class of the repository, and configuration getters with a default
  (`config.get("model", DEFAULT)` reads as the default).
- Wrappers: a function whose request reads its own parameters has its callers read as sites too, the arguments bound to
  the parameters (Kotlin named arguments too), up to four hops; a method is tied to a call by the receiver's declared type,
  an interface or base class of the repository that declares it (one site per implementation), or a name no other
  function has.
- What the code does with the reply: why it stopped checked, the reply or its text handed back, its text used, and parsed
  as JSON (Jackson, Gson, kotlinx.serialization, org.json, fastjson, or a repository helper named for it) with no handler
  or one that rethrows (`fails`) or a fallback (`default`). A reply handed back through any number of functions is
  followed to its parse by replyflow (`_far`).
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

from ...discover.base import read_text
from ..regex.extract import _ancestors, _t, _walk, parser
from . import jsontext as J, prompt as P, replyflow as RF

TRIGGER = re.compile(r"com\.openai\.|com\.anthropic\.|com\.google\.genai|com\.google\.cloud\.vertexai\.generativeai|com\.aallam\.openai|"
                     r"org\.springframework\.ai\.|dev\.langchain4j|com\.theokanning\.openai|io\.github\.sashirestela\.openai|com\.azure\.ai\.openai|"
                     r"/chat/completions|/v1/messages|[gG]enerateContent|/api/chat|/api/generate|/v1/responses|\"max_tokens\\?\"|"
                     r"\"max_completion_tokens\\?\"|\"maxOutputTokens\\?\"|[/}](?:v1/)?(?:messages|responses)\"|/v1/completions\b")
SDK = {"openai": re.compile(r"com\.openai\.|io\.github\.sashirestela\.openai"), "anthropic": re.compile(r"com\.anthropic\."),
       "genai": re.compile(r"com\.google\.genai"), "vertex": re.compile(r"com\.google\.cloud\.vertexai\.generativeai"),
       "aallam": re.compile(r"com\.aallam\.openai"), "spring": re.compile(r"org\.springframework\.ai\."),
       "lc4j": re.compile(r"dev\.langchain4j"), "theokanning": re.compile(r"com\.theokanning\.openai"),
       "azure": re.compile(r"com\.azure\.ai\.openai")}
ENDPOINTS = ((re.compile(r"/chat/completions\b"), "openai_chat"), (re.compile(r"/v1/messages\b|anthropic[\w.]*/(v1/)?messages\b"), "anthropic"),
             (re.compile(r":(stream)?[gG]enerateContent\b"), "gemini"), (re.compile(r"/api/(chat|generate)\b"), "openai_chat"),
             (re.compile(r"/v1/responses\b"), "openai_responses"))
# a model API's path at the end of a URL whose base comes from settings, and a request type named for a model request
SHARED_TAIL = re.compile(r"(?:/|\})(?:v1/)?(messages|responses)(?:/compact)?\b(?![/\w])")
MODEL_DTO = re.compile(r"\b(?:\w*Messages?Request|\w*Responses?Request|\w*ChatCompletions?Request|\w*CompletionRequest|\w*GenerateContentRequest)\b")
BODY_WRAPS = ("create", "ofString", "toRequestBody", "toRequestBodyOrNull", "fromValue", "writeValueAsString", "toJson", "encodeToString")
GEMINI_URL_MODEL = re.compile(r"/models/([\w.-]+):(?:stream)?[gG]enerate")
CAP_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "num_predict", "max_new_tokens")
STRUCT_KEYS = ("response_format", "response_schema", "response_json_schema", "tool_choice", "output_config", "output_format", "entity",
               "strict_json_schema", "tools", "functions", "function_declarations")
THINK_KEYS = ("reasoning_effort", "reasoning", "thinking", "thinking_config", "thinking_budget", "enable_thinking")
THINK_OFF = re.compile(r"(?i)^\"?(none|disabled|off|false|0|null)\"?$|ThinkingConfigDisabled|Effort\.NONE\b|\bNONE\b|\"disabled\"|"
                       r"thinkingBudget\(\s*0\s*\)|budget\w*\s*=\s*0\b|disabled\(\)")
FINISH = re.compile(r"finish_reason|stop_reason|finishReason|stopReason|FinishReason|StopReason|incompleteDetails|\"incomplete\"|"
                    r"FINISH_REASON|getFinishReason|getStopReason")
CUT_WORD = re.compile(r"(?i)length|max_tokens|max_output_tokens|MAX_TOKENS|LENGTH|truncat|incomplete")
TEXT_TAIL = re.compile(r"^(content|text|getContent|getText|outputText|choices|getChoices|message|getMessage|aiMessage|getResult|getOutput|"
                       r"candidates|getCandidates|output|singleText|getFirst|first|firstOrNull|get|orElse|orElseThrow|orElseGet|"
                       r"stream|map|mapNotNull|flatMap|filter|collect|joinToString|toList|findFirst|trim|strip)$")
TEXT_USE = re.compile(r"\.(content|text|getContent|getText|outputText|choices|getChoices|message|getMessage|aiMessage|candidates|"
                      r"getCandidates|output|getOutput|getResult|singleText)\b")
JSON_CALL = re.compile(r"(?:^|\.)(readValue|readTree|fromJson|decodeFromString|parseToJsonElement|parseObject|parseArray|parseString|"
                       r"treeToValue|convertValue|readerFor|fromJSON|parseJson|toJSONObject|parseReader)$|^(?:new\s+)?(JSONObject|JSONArray|JsonParser)$")
ROLE_WORDS = (("system", "system"), ("developer", "developer"), ("user", "user"), ("human", "user"), ("assistant", "assistant"),
              ("ai", "assistant"), ("model", "assistant"), ("tool", "history"), ("function", "history"))
FN_DECL = ("method_declaration", "constructor_declaration", "function_declaration", "secondary_constructor", "compact_constructor_declaration")
FN_TYPES = FN_DECL + ("lambda_expression", "lambda_literal", "anonymous_function")
CLASS_TYPES = ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "object_declaration",
               "companion_object")
CALL_TYPES = ("method_invocation", "object_creation_expression", "call_expression")
MAX_HOPS = 4
MAX_DEPTH = 6
STEP_BUDGET = 6000
KT_PARSER = None


def _kt_parser():
    global KT_PARSER
    if KT_PARSER is None:
        from tree_sitter import Language, Parser
        import tree_sitter_kotlin
        KT_PARSER = Parser(Language(tree_sitter_kotlin.language()))
    return KT_PARSER


def _snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    return s.lower()


def _key(name: str) -> str:
    """A builder method or a setter as a request key: `maxCompletionTokens` / `setMaxTokens` / `withMaxTokens` -> max_..."""
    n = re.sub(r"^(set|with)(?=[A-Z])", "", name)
    k = _snake(n)
    return {"model_name": "model", "model_id": "model", "system_prompt": "system", "system_message": "system", "max_output_token": "max_output_tokens",
            "max_completion_token": "max_completion_tokens", "max_token": "max_tokens", "num_predict": "num_predict"}.get(k, k)


# --- the two grammars, behind one set of helpers ------------------------------------------------------------------------

class Call:
    __slots__ = ("node", "recv", "name", "args", "lam", "new")

    def __init__(self, node, recv, name, args, lam, new=False):
        self.node, self.recv, self.name, self.args, self.lam, self.new = node, recv, name, args, lam, new


def _call(n) -> Call | None:
    """The parts of a call node of either grammar: receiver, name, arguments [(name or None, node)], trailing lambda."""
    if n is None:
        return None
    if n.type == "method_invocation":
        a = n.child_by_field_name("arguments")
        return Call(n, n.child_by_field_name("object"), _t(n.child_by_field_name("name")),
                    [(None, c) for c in (a.named_children if a is not None else []) if c.type not in ("comment", "line_comment", "block_comment")], None)
    if n.type == "object_creation_expression":
        a = n.child_by_field_name("arguments")
        ty = re.sub(r"<.*", "", _t(n.child_by_field_name("type")), flags=re.S).split(".")[-1]
        return Call(n, None, ty, [(None, c) for c in (a.named_children if a is not None else []) if "comment" not in c.type], None, True)
    if n.type != "call_expression" or not n.children:
        return None
    head, lam, args = n.children[0], None, []
    for c in n.children[1:]:
        if c.type == "value_arguments":
            for va in c.named_children:
                if va.type != "value_argument":
                    continue
                kids = [x for x in va.children if x.type not in ("comment", "line_comment", "multiline_comment")]
                if len(kids) >= 3 and kids[0].type == "identifier" and _t(kids[1]) == "=":
                    args.append((_t(kids[0]), kids[2]))
                elif va.named_children:
                    args.append((None, va.named_children[-1]))
        elif c.type == "annotated_lambda":
            lam = next((x for x in c.named_children if x.type == "lambda_literal"), None)
        elif c.type == "call_suffix":
            for cc in c.children:
                if cc.type == "annotated_lambda":
                    lam = next((x for x in cc.named_children if x.type == "lambda_literal"), None)
    if head.type == "call_expression" and not args and lam is not None:     # `client.post(url) { ... }`
        inner = _call(head)
        if inner is not None:
            inner.node, inner.lam = n, lam
            return inner
    if head.type == "navigation_expression":
        ids = [x for x in head.named_children]
        name = _t(ids[-1]) if ids else ""
        recv = ids[0] if len(ids) >= 2 else None
        return Call(n, recv, name, args, lam)
    if head.type == "identifier":
        return Call(n, None, _t(head), args, lam)
    return Call(n, head, "", args, lam)


def _calls(root):
    for n in _walk(root):
        if n.type in CALL_TYPES:
            if n.type == "call_expression" and n.parent is not None and n.parent.type == "call_expression" and n.parent.children[0] == n \
                    and not any(c.type == "value_arguments" for c in n.parent.children):
                continue        # the inner part of `f(x) { ... }`: read as the outer call
            c = _call(n)
            if c is not None and c.name:
                yield c


def _strip(n):
    """Parentheses, casts, `!!`, `.build()`, `.toBuilder()`, value wrappers around a value."""
    for _ in range(10):
        if n is None:
            return None
        if n.type in ("parenthesized_expression",) and n.named_children:
            n = n.named_children[0]
        elif n.type in ("cast_expression",):
            n = n.child_by_field_name("value") or n.named_children[-1]
        elif n.type == "as_expression" and n.named_children:
            n = n.named_children[0]
        elif n.type in ("unary_expression", "postfix_expression") and _t(n).endswith("!!") and n.named_children:
            n = n.named_children[0]
        elif n.type in CALL_TYPES:
            c = _call(n)
            if c is not None and c.recv is not None and c.name in ("build", "toBuilder", "trimIndent", "trim", "strip", "stripIndent",
                                                                   "toLong", "toInt", "longValue", "intValue", "asString", "toString") and not c.args:
                n = c.recv
            elif c is not None and c.name in ("valueOf", "of", "from", "JsonValue", "ModelId", "Optional", "ofNullable") \
                    and len(c.args) == 1 and not re.match(r"^(List|Set|Map|SystemMessage|UserMessage|AiMessage|Content|Part)$", _t(c.recv)):
                n = c.args[0][1]
            else:
                return n
        else:
            return n
    return n


def _fn_of(n):
    return next((a for a in _ancestors(n) if a.type in FN_TYPES), None)


def _top_fn(n):
    out = None
    for a in _ancestors(n) if n is not None else []:
        if a.type in FN_DECL:
            return a
    return out


def _named(fn):
    return fn if fn is None or fn.type in FN_DECL else _top_fn(fn)


def _fn_name(fn) -> str:
    if fn is None or fn.type not in FN_DECL:
        return ""
    nm = fn.child_by_field_name("name")
    if nm is None:
        nm = next((c for c in fn.children if c.type in ("identifier", "simple_identifier")), None)
    if fn.type in ("constructor_declaration", "secondary_constructor", "compact_constructor_declaration"):
        return "<init>"
    return _t(nm)


def _class_of(n):
    return next((a for a in _ancestors(n) if a.type in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration",
                                                         "object_declaration")), None)


def _class_name(c) -> str:
    if c is None:
        return ""
    nm = c.child_by_field_name("name") or next((x for x in c.children if x.type in ("identifier", "type_identifier")), None)
    return _t(nm)


def _symbol(fn) -> str:
    f = _named(fn)
    c = _class_of(f) if f is not None else None
    name = _fn_name(f)
    return f"{_class_name(c)}.{name}" if c is not None and name else name


def _type_name(ty: str) -> str:
    return re.sub(r"<.*", "", ty or "", flags=re.S).replace("?", "").strip().split(".")[-1]


def _params(fn) -> list[tuple[str, str]]:
    """(name, type) of a function's parameters, either grammar."""
    out = []
    if fn is None:
        return out
    if fn.type in ("method_declaration", "constructor_declaration", "lambda_expression"):
        ps = fn.child_by_field_name("parameters")
        for p in ps.named_children if ps is not None else []:
            if p.type in ("formal_parameter", "spread_parameter"):
                out.append((_t(p.child_by_field_name("name")) or _t(p.named_children[-1]), _t(p.child_by_field_name("type"))))
            elif p.type == "identifier":
                out.append((_t(p), ""))
        if fn.type == "lambda_expression" and ps is None and fn.named_children and fn.named_children[0].type == "identifier":
            out.append((_t(fn.named_children[0]), ""))
        return out
    for c in fn.children:
        if c.type == "function_value_parameters":
            for p in c.named_children:
                if p.type == "parameter":
                    ids = [x for x in p.named_children if x.type == "identifier"]
                    ty = next((x for x in p.named_children if x.type.endswith("_type")), None)
                    if ids:
                        out.append((_t(ids[0]), _t(ty)))
        if c.type == "lambda_parameters":
            for p in c.named_children:
                out.append((_t(p.named_children[0]) if p.named_children else _t(p), ""))
    return out


def _body(fn):
    if fn is None:
        return None
    b = fn.child_by_field_name("body")
    if b is not None:
        return b
    for c in fn.children:
        if c.type in ("function_body", "block", "statements"):
            return c
    return fn if fn.type == "lambda_literal" else None


def _str_value(n, kotlin: bool) -> tuple[str, list] | None:
    """A string literal's text, with its template holes as [(offset, node or name)]; None when `n` is not one."""
    if n.type == "string_literal" and not kotlin:
        s = _t(n)
        if s.startswith('"""'):
            body = s[3:-3]
            body = body.split("\n", 1)[1] if "\n" in body else body
            return textwrap.dedent(body), []
        return _unesc(s[1:-1]), []
    if n.type in ("string_literal", "multiline_string_literal") and kotlin:
        raw, holes = [], []
        for c in n.children:
            if c.type == "interpolation":
                holes.append((len("".join(raw)), c.named_children[0] if c.named_children else None))
                raw.append("\x00")
            elif c.type in ("string_content", "escape_sequence", "character_escape"):
                raw.append(_t(c) if n.type == "multiline_string_literal" else _unesc(_t(c)))
        text = "".join(raw)
        out, k = [], 0
        for i, part in enumerate(re.split(r"(\$[A-Za-z_]\w*|\x00)", text)):
            if part == "\x00":
                out.append(("hole", holes[k][1] if k < len(holes) else None))
                k += 1
            elif part.startswith("$") and len(part) > 1:
                out.append(("name", part[1:]))
            elif part:
                out.append(("lit", part))
        return "", out
    if n.type == "character_literal":
        return _t(n)[1:-1], []
    return None


def _unesc(s: str) -> str:
    simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "b": "\b", "f": "\f", "$": "$", "s": " "}
    return re.sub(r"\\(u[0-9a-fA-F]{4}|.)", lambda m: simple.get(m.group(1), chr(int(m.group(1)[1:], 16)) if m.group(1)[0] == "u" and len(m.group(1)) == 5
                                                                 else m.group(1)), s)


# --- files and the repository -----------------------------------------------------------------------------------------

class Mod:
    def __init__(self, repo: Repo, rel: str, src: str):
        self.repo, self.rel, self.src = repo, rel, src
        self.kotlin = rel.endswith((".kt", ".kts"))
        self.b = src.encode("utf-8", "replace")
        self.tree = (_kt_parser() if self.kotlin else parser("java")).parse(self.b)
        self.sdks = {k: bool(rx.search(src)) for k, rx in SDK.items()}
        self._writes: dict = {}
        self.lang = "kotlin" if self.kotlin else "java"

    def where(self, n) -> str:
        return f"{self.rel}:{n.start_point[0] + 1}"

    def writes(self, fn) -> dict:
        """name -> [(pos, rhs node, stmt)] in a function (or the file's top level), in source order; also `x += ...` and
        `x.append(...)`-style updates are found by the callers."""
        key = fn.start_byte if fn is not None else -1
        if key in self._writes:
            return self._writes[key]
        out: dict = {}
        root = fn if fn is not None else self.tree.root_node
        for n in _walk(root):
            if n.type == "variable_declarator":
                v = n.child_by_field_name("value")
                if v is not None:
                    out.setdefault(_t(n.child_by_field_name("name")), []).append((n.start_byte, v, n, "="))
            elif n.type == "assignment_expression":
                left = n.child_by_field_name("left")
                nm = _t(left.child_by_field_name("field")) if left is not None and left.type == "field_access" else _t(left)
                out.setdefault(nm, []).append((n.start_byte, n.child_by_field_name("right"), n, _t(n.child_by_field_name("operator"))))
            elif n.type == "property_declaration":
                vd = next((c for c in n.named_children if c.type == "variable_declaration"), None)
                kids = n.children
                eq = next((i for i, c in enumerate(kids) if _t(c) == "="), None)
                if vd is not None and eq is not None and eq + 1 < len(kids):
                    out.setdefault(_t(vd.named_children[0]) if vd.named_children else _t(vd), []).append((n.start_byte, kids[eq + 1], n, "="))
                elif vd is not None:        # `val x by lazy { ... }` / delegated
                    dl = next((c for c in n.named_children if c.type == "property_delegate"), None)
                    if dl is not None and dl.named_children:
                        out.setdefault(_t(vd.named_children[0]), []).append((n.start_byte, dl.named_children[-1], n, "="))
            elif n.type == "assignment":
                left = n.child_by_field_name("left") or (n.named_children[0] if n.named_children else None)
                right = n.child_by_field_name("right") or (n.named_children[-1] if n.named_children else None)
                op = next((_t(c) for c in n.children if _t(c) in ("=", "+=")), "=")
                nm = _t(left.named_children[-1]) if left is not None and left.type == "navigation_expression" and \
                    left.named_children and left.named_children[0].type == "this_expression" else _t(left)
                out.setdefault(nm, []).append((n.start_byte, right, n, op))
        self._writes[key] = out
        return out


class Repo:
    def __init__(self, root: Path, files: list[str]):
        self.root, self.files = Path(root), files
        self._mods: dict = {}
        self.classes: dict[str, list[str]] = {}     # class / interface / object name -> files declaring it
        self.fn_count: dict[str, int] = {}          # function name -> declarations in the repository
        self.texts: dict[str, str] = {}
        for rel in files:
            src = read_text(self.root / rel) or ""
            self.texts[rel] = src
            for mm in re.finditer(r"\b(?:class|interface|object|enum|record)\s+([A-Z]\w*)", src):
                self.classes.setdefault(mm.group(1), []).append(rel)
            for mm in re.finditer(r"(?m)^\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:(?:public|private|protected|internal|static|final|abstract|override|"
                                  r"open|suspend|synchronized|default|inline|operator)\s+)*(?:fun\s+(?:<[^>]*>\s*)?(?:[\w.<>?]+\.)?(\w+)\s*\(|"
                                  r"[\w.<>\[\], ?]+\s+(\w+)\s*\([^;{]*\)\s*(?:throws [\w., ]+)?\s*[{;])", src):
                nm = mm.group(1) or mm.group(2)
                if nm and nm not in ("if", "for", "while", "switch", "catch", "return", "new"):
                    self.fn_count[nm] = self.fn_count.get(nm, 0) + 1
        self._ai = None

    def mod(self, rel: str) -> Mod | None:
        if rel not in self._mods:
            src = self.texts.get(rel)
            if src is None:
                src = read_text(self.root / rel) or ""
            try:
                self._mods[rel] = Mod(self, rel, src) if src else None
            except Exception:       # noqa: BLE001 -- a file the parser cannot read is skipped
                self._mods[rel] = None
        return self._mods[rel]

    def class_nodes(self, name: str):
        for rel in self.classes.get(name, [])[:6]:
            m = self.mod(rel)
            if m is None:
                continue
            for n in _walk(m.tree.root_node):
                if n.type in CLASS_TYPES[:-1] and _class_name(n) == name:
                    yield m, n

    def member(self, cname: str, name: str, m: Mod | None = None, cls=None):
        """A field or constant `name` of a class (its initializer, or the value its constructors set): (Mod, value node, class)."""
        targets = [(m, cls)] if cls is not None else list(self.class_nodes(cname))
        for mm, c in targets:
            got = _member_in(mm, c, name)
            if got is not None:
                return got
        return None

    def supers(self, m: Mod, cls) -> set[str]:
        """Names a class extends or implements (its header)."""
        if cls is None:
            return set()
        body = next((c for c in cls.children if c.type in ("class_body", "interface_body", "enum_body")), None)
        head = m.b[cls.start_byte:(body.start_byte if body is not None else cls.end_byte)].decode("utf-8", "replace")
        head = re.sub(r"\([^()]*\)", "()", head)
        mm = re.search(r"(?:extends|implements|:)\s*(.*)$", head, re.S)
        return {_type_name(x) for x in re.findall(r"[A-Z][\w.]*", mm.group(1))} if mm else set()

    def ai_services(self) -> dict:
        """Interfaces of the repository built by LangChain4j's AiServices: name -> [(Mod, builder chain node)]."""
        if self._ai is None:
            self._ai = {}
            for rel, src in self.texts.items():
                # declarative AI services (quarkus-langchain4j `@RegisterAiService`): the framework builds the interface and
                # injects it; no builder in the code, so the model is not named here
                for mm in re.finditer(r"@RegisterAiService\b[\s\S]{0,1500}?\binterface\s+([A-Z]\w*)", src):
                    self._ai.setdefault(mm.group(1), [])
                if "AiServices" not in src:
                    continue
                m = self.mod(rel)
                if m is None:
                    continue
                for c in _calls(m.tree.root_node):
                    if c.name in ("builder", "create") and _t(c.recv) == "AiServices" and c.args:
                        iface = re.sub(r"(::class(\.java)?|\.class)$", "", _t(c.args[0][1])).split(".")[-1]
                        top = c.node
                        while top.parent is not None and top.parent.type in ("method_invocation", "navigation_expression", "call_expression") \
                                and (top.parent.type != "method_invocation" or top.parent.child_by_field_name("object") == top):
                            top = top.parent
                        self._ai.setdefault(iface, []).append((m, top))
        return self._ai


def _member_in(m: Mod, cls, name: str):
    body = next((c for c in cls.children if c.type in ("class_body", "interface_body", "enum_body")), None)
    for n in _walk(body) if body is not None else []:
        if n.type in FN_TYPES and n.type not in ("constructor_declaration", "secondary_constructor"):
            continue
        if n.type == "variable_declarator" and _t(n.child_by_field_name("name")) == name and _class_of(n) == cls:
            v = n.child_by_field_name("value")
            if v is not None:
                return m, v, cls
        if n.type == "property_declaration" and _fn_of(n) is None:
            vd = next((c for c in n.named_children if c.type == "variable_declaration"), None)
            if vd is not None and _t(vd).split(":")[0].strip() == name:
                kids = n.children
                eq = next((i for i, c in enumerate(kids) if _t(c) == "="), None)
                if eq is not None and eq + 1 < len(kids):
                    return m, kids[eq + 1], cls
    for n in _walk(cls):        # Kotlin primary constructor default, then a constructor's assignment
        if n.type == "class_parameter" and n.named_children and any(_t(x) == name for x in n.named_children if x.type == "identifier"):
            kids = n.children
            eq = next((i for i, c in enumerate(kids) if _t(c) == "="), None)
            if eq is not None and eq + 1 < len(kids):
                return m, kids[eq + 1], cls
    for n in _walk(cls):
        if n.type in ("constructor_declaration", "secondary_constructor") or n.type == "anonymous_initializer":
            for k, ws in m.writes(n).items():
                if k == name and ws:
                    return m, ws[-1][1], cls
    return None


# --- reading values ---------------------------------------------------------------------------------------------------

CONFIG_GET = re.compile(r"^(get\w*|getOrDefault|getProperty|getString|getenv|optString|opt|getOptional|orElse)$")


class Ev:
    """Reads values in one function, with its parameters bound to a caller's arguments."""

    def __init__(self, m: Mod, fn, pos: int, bind: dict | None = None, steps: list | None = None, depth: int = 0):
        self.m, self.fn, self.pos, self.bind = m, fn, pos, bind or {}
        self.steps = steps if steps is not None else [0]
        self.depth = depth
        self.used: set[str] = set()
        self.fields_used: set[str] = set()     # fields the class's constructor sets from its parameters
        self.cache_control = False
        self.named = _named(fn)
        self.own = {n for n, _ in _params(self.named)} if self.named is not None else set()
        for f in [fn] + [a for a in _ancestors(fn) if a.type in FN_TYPES] if fn is not None else []:
            self.own |= {n for n, _ in _params(f)} if f is not None and f.type in ("lambda_expression", "lambda_literal") else set()

    def at(self, pos: int) -> Ev:
        e = Ev(self.m, self.fn, pos, self.bind, self.steps, self.depth)
        e.used = self.used
        return e

    def _tick(self) -> bool:
        self.steps[0] += 1
        return self.steps[0] < STEP_BUDGET and self.depth < MAX_DEPTH

    def sub(self, m: Mod, fn, pos: int, bind: dict | None = None) -> Ev:
        e = Ev(m, fn, pos, bind, self.steps, self.depth + 1)
        return e

    # names
    def lookup(self, name: str):
        """(Ev, node) a name holds at `pos`: the last write before it in this function or an enclosing one, a bound
        parameter, a field or constant of the class; ("param", name) for an unbound parameter; None."""
        f = self.fn
        while True:
            ws = [w for w in self.m.writes(f).get(name, []) if w[0] < self.pos and w[3] == "="] if f is not None else []
            ws = [w for w in ws if not _in_other_branch(w[2], self.pos)] or ws
            if ws:
                return self.at(ws[-1][0]), ws[-1][1]
            if f is None or f.type in FN_DECL:
                break
            f = _fn_of(f)
        if name in self.bind:
            return self.bind[name]
        if name in self.own:
            self.used.add(name)
            return "param", name
        cls = _class_of(self.fn or self.m.tree.root_node) if self.fn is not None else None
        for c in [cls] + [a for a in _ancestors(cls) if a.type in CLASS_TYPES] if cls is not None else []:
            got = _member_in(self.m, c, name)
            if got is not None:
                mm, v, _ = got
                vf = _fn_of(v)
                if vf is not None and vf.type in ("constructor_declaration", "secondary_constructor") and \
                        _t(_strip(v)) in {p for p, _ in _params(vf)}:
                    self.fields_used.add(name)      # set by the constructor from its parameter: the caller's value
                    return "param", name
                return self.sub(mm, vf, v.start_byte), v
        top = self.m.writes(None).get(name)      # a top-level constant of the file (Kotlin)
        if top:
            w = top[0]
            if _fn_of(w[2]) is None:
                return self.sub(self.m, None, w[0]), w[1]
        if re.match(r"^[A-Z][A-Z0-9_]+$", name):        # a constant imported from another class
            imp = re.search(rf"(?m)^\s*import\s+(?:static\s+)?[\w.]*\.(\w+)\.{name}\b", self.m.src)
            if imp:
                got = self.m.repo.member(imp.group(1), name)
                if got is not None:
                    return self.sub(got[0], _fn_of(got[1]), got[1].start_byte), got[1]
        return None

    def updates(self, name: str, kinds=("append", "add", "put", "addProperty", "set", "putAll")) -> list:
        """Calls on `name` in this function before `pos`: `sb.append(x)`, `list.add(x)`, `body.put("k", v)`."""
        out = []
        f = self.fn
        body = _body(_named(f)) if f is not None else None
        for c in _calls(body) if body is not None else []:
            if c.node.start_byte >= self.pos or _t(c.recv) != name or c.name not in kinds:
                continue
            if _in_other_branch(c.node, self.pos):
                continue
            out.append(c)
        return out

    def mutations(self, name: str) -> list:
        """Builder calls on a variable before `pos` (`builder.maxTokens(n)`, `req.setMaxTokens(n)`, `x.apply { ... }`)."""
        out = []
        body = _body(_named(self.fn)) if self.fn is not None else None
        for c in _calls(body) if body is not None else []:
            if c.node.start_byte >= self.pos or c.node.start_byte < 0:
                continue
            r = c.recv
            while r is not None and r.type in CALL_TYPES:      # `builder.a(x).b(y)` on its own line
                rc = _call(r)
                r = rc.recv if rc is not None else None
            if r is not None and _t(r) in (name, f"this.{name}"):
                out.append(c)
        return out

    def text(self, n, model: bool = False) -> list[P.Part]:
        if n is None:
            return []
        if not self._tick():
            return P.unk(_t(n), self.m.where(n))
        n = _strip(n)
        sv = _str_value(n, self.m.kotlin)
        if sv is not None:
            s, parts = sv
            if not parts:
                return P.lit(s, self.m.where(n))
            out: list[P.Part] = []
            for kind, v in parts:
                if kind == "lit":
                    out += P.lit(v, self.m.where(n))
                elif kind == "name":
                    out += self._name_text(v, n, model)
                elif v is not None:
                    out += self.text(v, model)
            return out
        t = n.type
        if t in ("decimal_integer_literal", "integer_literal", "number_literal", "long_literal", "true", "false", "boolean_literal"):
            return P.lit(_t(n))
        if t == "null_literal" or _t(n) == "null":
            return []
        if t == "binary_expression":
            op = _t(n.child_by_field_name("operator")) or next((_t(c) for c in n.children if not c.is_named), "")
            left, right = n.child_by_field_name("left") or n.named_children[0], n.child_by_field_name("right") or n.named_children[-1]
            if op == "+":
                return self.text(left, model) + self.text(right, model)
            if op == "?:":
                return P.either(self.text(left, model), self.text(right, model), _t(n), self.m.where(n)) if not model else \
                    (self.text(right, model) if not P.static(self.text(left, model)) else self.text(left, model))
            return P.var(_t(n), self.m.where(n))
        if t in ("ternary_expression", "if_expression"):
            br = [c for c in n.named_children][1:]
            if t == "if_expression":
                br = [c for c in n.named_children if c.type not in ("parenthesized_expression",)][-2:]
                br = [x.named_children[-1] if x.type in ("control_structure_body", "block") and x.named_children else x for x in br]
            if len(br) >= 2:
                a, b = self.text(br[-2], model), self.text(br[-1], model)
                if model:
                    return a if P.static(a) else b
                return P.either(a, b, _t(n), self.m.where(n))
            return P.var(_t(n), self.m.where(n))
        if t in ("identifier", "simple_identifier"):
            return self._name_text(_t(n), n, model)
        if t in ("field_access", "navigation_expression"):
            obj = n.child_by_field_name("object") if t == "field_access" else (n.named_children[0] if n.named_children else None)
            fld = _t(n.child_by_field_name("field")) if t == "field_access" else (_t(n.named_children[-1]) if len(n.named_children) > 1 else "")
            return self._selector(obj, fld, n, model)
        if t in CALL_TYPES:
            return self._call_text(n, model)
        if t in ("string_template", "multiline_string_literal"):
            return P.var(_t(n), self.m.where(n))
        return P.unk(_t(n), self.m.where(n))

    def _name_text(self, name: str, n, model: bool) -> list[P.Part]:
        got = self.lookup(name)
        if got is None:
            return P.unk(name, self.m.where(n))
        if got[0] == "param":
            return P.var(name, self.m.where(n))
        ev, v = got
        if v is None:
            return P.unk(name, self.m.where(n))
        if isinstance(ev, Ev) and ev.fn == self.fn and ev.m is self.m:
            base = ev.text(v, model)
            sb = self._builder_text(name, model)
            return base + sb if sb is not None else base
        e = ev
        out = e.text(v, model)
        self.used |= e.used & self.own if e.m is self.m and e.fn == self.fn else set()
        return out

    def _builder_text(self, name: str, model: bool):
        ups = [c for c in self.updates(name, ("append", "appendLine", "add", "plusAssign")) if c.args]
        adds = [w for w in self.m.writes(self.fn).get(name, []) if w[3] == "+=" and w[0] < self.pos] if self.fn is not None else []
        if not ups and not adds:
            return None
        items = sorted([(c.node.start_byte, c.args[0][1]) for c in ups] + [(w[0], w[1]) for w in adds], key=lambda x: x[0])
        out: list[P.Part] = []
        for _, a in items:
            p = self.text(a, model)
            loop = any(x.type in ("for_statement", "enhanced_for_statement", "while_statement", "for_expression") for x in _ancestors(a))
            out += P.var(_t(a), self.m.where(a)) if loop and not P.static(p) else p
        return out

    def _selector(self, obj, fld: str, n, model: bool) -> list[P.Part]:
        ot = _t(obj)
        if ot == "this" or (obj is not None and obj.type == "this_expression"):
            return self._name_text(fld, n, model)
        if obj is not None and obj.type in ("identifier", "simple_identifier"):
            got = self.lookup(ot)
            if got is not None and got[0] != "param":
                ev, v = got
                sv = _strip(v) if v is not None else None
                if sv is not None and sv.type in ("identifier", "simple_identifier") and (ev is not self or _t(sv) != ot):
                    return ev._selector(sv, fld, n, model)      # a bound parameter: read the caller's value
                c = _call(sv) if sv is not None else None
                if c is not None and (c.new or (c.name[:1].isupper() and c.recv is None)):     # `req = LlmRequest(text = x)`; `req.text`
                    for an, av in c.args:
                        if an == fld:
                            return ev.text(av, model)
                return P.var(_t(n), self.m.where(n))
            if got is not None and got[0] == "param":
                self.used.add(ot)
                return P.var(_t(n), self.m.where(n))
            if ot in self.bind:
                bev, bv = self.bind[ot]
                c = _call(_strip(bv))
                if c is not None:
                    for an, av in c.args:
                        if an == fld:
                            return bev.text(av, model)
                return P.var(_t(n), self.m.where(n))
            if ot[:1].isupper():      # `Cls.CONST`
                got = self.m.repo.member(ot, fld)
                if got is not None:
                    return self.sub(got[0], _fn_of(got[1]), got[1].start_byte).text(got[1], model)
                if model and re.match(r"^[A-Z][A-Z0-9_]+$", fld):
                    return P.lit(_enum_model(fld), self.m.where(n))
                return P.unk(_t(n), self.m.where(n))
        if obj is not None and obj.type in ("identifier", "simple_identifier", "field_access", "navigation_expression") and re.match(r"^[a-z]\w*$", fld):
            got = _field_default(self, obj, fld)        # a configured value read as a field: the code's default for it
            if got is not None:
                d = self.sub(got[0], _fn_of(got[1]), got[1].start_byte).text(got[1], model)
                if d and P.static(d):
                    return d
        if model and re.match(r"^[A-Z][A-Z0-9_]+$", fld) and re.search(r"Model|ChatModel|ModelName", ot):
            return P.lit(_enum_model(fld), self.m.where(n))
        if obj is not None and obj.type in ("field_access", "navigation_expression") and re.match(r"^[A-Z]", fld):
            return P.unk(_t(n), self.m.where(n))
        return P.var(_t(n), self.m.where(n))

    def _call_text(self, n, model: bool) -> list[P.Part]:
        c = _call(n)
        if c is None:
            return P.unk(_t(n), self.m.where(n))
        args = [a for _, a in c.args]
        if c.name in ("format", "formatted") and args:
            fmt, rest = (args[0], args[1:]) if c.name == "format" and (c.recv is None or _t(c.recv) == "String") else (c.recv, args)
            return self._format(fmt, rest)
        if c.name == "join" and _t(c.recv) == "String":
            return P.var(_t(n), self.m.where(n))
        if c.name == "toString" and c.recv is not None:
            return self.text(c.recv, model)
        if c.name in ("buildString",) and c.lam is not None:
            out = []
            for cc in _calls(c.lam):
                if cc.name in ("append", "appendLine") and cc.recv is None and cc.args:
                    out += self.text(cc.args[0][1], model)
            return out
        if CONFIG_GET.match(c.name) and len(args) == 2 and (_str_value(_strip(args[0]), self.m.kotlin) is not None or
                                                            re.match(r"^[A-Z_][A-Z0-9_.]*$", _t(args[0]))):
            d = self.text(args[1], model)       # `config.get("model", DEFAULT)`: the code's default
            return d if d and P.static(d) else P.same(_t(n), self.m.where(n))
        if c.name in ("getenv", "getProperty", "getRequiredProperty") and len(args) == 1:
            return P.same(_t(n), self.m.where(n))
        if c.name in ("readString", "readAllBytes", "readText", "getResourceAsStream", "readAllLines", "getResource", "loadResource"):
            return P.same(_t(n), self.m.where(n))
        if model and c.name in ("of", "from", "known") and args:
            return self.text(args[0], model)
        tgt = self.target(c)
        if tgt is not None:
            ev, fn = tgt
            ret = _returned(fn)
            if ret is not None:
                out = ev.text(ret, model)
                for k in ev.used:
                    if k in ev.bind:
                        bev, bv = ev.bind[k]
                        if bev is self:
                            self.used |= _names_in(bv) & self.own
                return out
        if c.recv is not None and _t(c.recv).startswith("\""):
            return self.text(c.recv, model)
        mine = set().union(*(_names_in(a) for a in args + ([c.recv] if c.recv is not None else []))) & self.own
        self.used |= {x for x in mine if x not in self.bind}
        return P.var(_t(n), self.m.where(n)) if mine else P.unk(_t(n), self.m.where(n))

    def _format(self, fmt, rest) -> list[P.Part]:
        fp = self.text(fmt)
        if not fp or not P.static(fp):
            return fp + [p for a in rest for p in self.text(a)]
        s = P.text_of(fp)
        out: list[P.Part] = []
        bits = re.split(r"(%(?:\d+\$)?[-#+ 0,(]*\d*(?:\.\d+)?[sdfnbxXc%])", s)
        k = 0
        for b in bits:
            if re.match(r"^%(?:\d+\$)?[-#+ 0,(]*\d*(?:\.\d+)?[sdfbxXc]$", b):
                out += self.text(rest[k]) if k < len(rest) else P.var(b)
                k += 1
            elif b == "%n":
                out += P.lit("\n")
            elif b == "%%":
                out += P.lit("%")
            else:
                out += P.lit(b, self.m.where(fmt))
        return out

    def target(self, c: Call):
        """A function of the repository a call reaches (same class, or `Cls.f(...)`), with its parameters bound: (Ev, fn)."""
        if self.depth >= MAX_DEPTH - 1:
            return None
        r = _t(c.recv) if c.recv is not None else ""
        cls = _class_of(self.fn) if self.fn is not None else None
        cands = []
        if r in ("", "this") and cls is not None:
            cands = [(self.m, f) for f in _fns_in(cls, c.name)]
        if not cands and r == "":
            cands = [(self.m, f) for f in _walk(self.m.tree.root_node) if f.type == "function_declaration" and _class_of(f) is None and _fn_name(f) == c.name]
        if not cands and r[:1].isupper() and "." not in r and self.m.repo.fn_count.get(c.name, 0) >= 1:
            for mm, cn in self.m.repo.class_nodes(r):
                cands += [(mm, f) for f in _fns_in(cn, c.name)]
        if not cands and r and r[:1].islower() and re.fullmatch(r"(this\.)?\w+", r) and self.m.repo.fn_count.get(c.name, 0) >= 1:
            ty = _recv_type(self.m, self.fn, c.recv)      # `parser.parse(raw)` on a field or local of a class of the repository
            for mm, cn in self.m.repo.class_nodes(ty) if ty in self.m.repo.classes else []:
                cands += [(mm, f) for f in _fns_in(cn, c.name)]
        cands = [(mm, f) for mm, f in cands if _arity_ok(f, c)]
        if len(cands) != 1:
            return None
        mm, f = cands[0]
        if f == _named(self.fn):
            return None
        return self.sub(mm, f, f.end_byte, _bind_args(self, c, f)), f

    def int_of(self, n) -> int | None:
        if n is None or not self._tick():
            return None
        n = _strip(n)
        if n is None:
            return None
        s = _t(n).replace("_", "")
        mm = re.fullmatch(r"(\d+)[lL]?", s)
        if mm:
            return int(mm.group(1))
        if n.type in ("identifier", "simple_identifier"):
            got = self.lookup(_t(n))
            if got is None or got[0] == "param":
                return None
            return got[0].int_of(got[1])
        if n.type in ("elvis_expression", "binary_expression") and len(n.named_children) == 2 and \
                any(ch.type == "?:" for ch in n.children):
            # `maxOutputTokens ?: 1024`: the fallback is the cap whenever the caller hands no value
            v = self.int_of(n.named_children[0])
            return v if v is not None else self.int_of(n.named_children[-1])
        if n.type in ("field_access", "navigation_expression"):
            obj = n.child_by_field_name("object") if n.type == "field_access" else n.named_children[0]
            fld = _t(n.child_by_field_name("field")) if n.type == "field_access" else _t(n.named_children[-1])
            if _t(obj) == "this" or obj.type == "this_expression":
                got = self.lookup(fld)
                return got[0].int_of(got[1]) if got is not None and got[0] != "param" else None
            if _t(obj)[:1].isupper():
                got = self.m.repo.member(_t(obj), fld)
                return self.sub(got[0], _fn_of(got[1]), got[1].start_byte).int_of(got[1]) if got is not None else None
            got = _field_default(self, obj, fld)        # `options.maxTokens`: the default its declared type gives it
            return self.sub(got[0], _fn_of(got[1]), got[1].start_byte).int_of(got[1]) if got is not None else None
        if n.type in CALL_TYPES:
            c = _call(n)
            if c is not None and c.name in ("min", "coerceAtMost") and c.args:
                vals = [self.int_of(a) for _, a in c.args] + ([self.int_of(c.recv)] if c.recv is not None and c.name == "coerceAtMost" else [])
                vals = [v for v in vals if v is not None]
                return min(vals) if vals else None
            if c is not None and CONFIG_GET.match(c.name) and len(c.args) == 2:
                return self.int_of(c.args[1][1])
            if c is not None and c.recv is not None and not c.args and re.fullmatch(r"get[A-Z]\w*", c.name):
                # a getter of a field the declared type gives a default (`request.getMaxTokens()`, `int maxTokens = 64`)
                got = _field_default(self, c.recv, c.name[3].lower() + c.name[4:])
                return self.sub(got[0], _fn_of(got[1]), got[1].start_byte).int_of(got[1]) if got is not None else None
            if c is not None and c.name in ("parseInt", "parseLong", "toInt", "toLong", "toIntOrNull") and c.args:
                v = self.text(c.args[0][1])
                return int(P.text_of(v)) if v and P.static(v) and P.text_of(v).isdigit() else None
        txt = P.text_of(self.text(n)) if n.type in ("string_literal",) else ""
        return int(txt) if txt.isdigit() else None


def _field_default(ev: Ev, obj, fld: str):
    """`options.maxTokens` where nothing in reach sets it: the default its declared type gives the field (a field of a type
    argument of the class's header too: `class A : Plugin<AOptions>` reading `opts.maxTokens`). (Mod, node) or None."""
    repo = ev.m.repo
    ty = _recv_type(ev.m, ev.fn, obj)
    tys = [ty] if ty and ty in repo.classes else []
    if not tys:
        cls = _class_of(ev.fn) if ev.fn is not None else None
        tys = [t for t in sorted(repo.supers(ev.m, cls)) if t in repo.classes] if cls is not None else []
    for t in tys:
        got = repo.member(t, fld)
        if got is not None:
            return got
    return None


def _in_other_branch(stmt, pos: int) -> bool:
    """`stmt` sits in a branch (if / else / when arm / catch) that does not hold `pos`."""
    for a in _ancestors(stmt):
        if a.type in FN_TYPES:
            return False
        if a.type in ("block", "control_structure_body", "when_entry", "catch_clause", "catch_block", "switch_block_statement_group") and \
                a.parent is not None and a.parent.type in ("if_statement", "if_expression", "when_expression", "try_statement", "try_expression",
                                                           "switch_block", "catch_clause"):
            if not (a.start_byte <= pos < a.end_byte):
                return a.parent.type not in ("try_statement", "try_expression") or a.type in ("catch_clause", "catch_block")
    return False


def _names_in(n) -> set[str]:
    return set(re.findall(r"\b[A-Za-z_]\w*\b", _t(n))) if n is not None else set()


def _fns_in(cls, name: str) -> list:
    body = next((c for c in cls.children if c.type in ("class_body", "interface_body", "enum_body")), None)
    out = []
    for n in _walk(body) if body is not None else []:
        if n.type in ("method_declaration", "function_declaration") and _fn_name(n) == name and _class_of(n) == cls:
            out.append(n)
    return out


LIST_ARG = re.compile(r"^\s*(?:[\w.]+\.subList\(|List\.of\(|listOf\(|mutableListOf\(|Arrays\.asList\(|Collections\.singletonList\(|"
                      r"new\s+ArrayList\b)")


def _arity_ok(fn, c: Call) -> bool:
    ps = _params(fn)
    if any(t.endswith("...") or "vararg" in t for _, t in ps):
        return True
    n = len(c.args) + (1 if c.lam is not None and len(ps) > len(c.args) else 0)
    if n == len(ps):
        # overloads of one arity (`embed(String)` and `embed(List<String>)`): a list handed to a text parameter, or text
        # to a list parameter, is the other overload
        for (_, ty), (an, a) in zip(ps, c.args):
            if an:
                break       # Kotlin named arguments: positions do not say which parameter
            at = _t(a)
            if re.match(r"(?:final\s+)?(?:String|CharSequence)\b|:\s*String\b", ty) and LIST_ARG.search(at) or \
                    re.search(r"\b(?:List|Collection|Iterable)<", ty) and re.match(r"\s*\"", at):
                return False
        return True
    return fn.type == "function_declaration" and n < len(ps) and "=" in _t(next((x for x in fn.children if x.type == "function_value_parameters"), fn))


def _bind_args(cev: Ev, c: Call, fn) -> dict:
    ps = [n for n, _ in _params(fn)]
    out, i = {}, 0
    for name, a in c.args:
        if name is not None and name in ps:
            out[name] = (cev, a)
        elif name is None and i < len(ps):
            out[ps[i]] = (cev, a)
        i += 1 if name is None else 0
    if c.lam is not None and ps and ps[-1] not in out:
        out[ps[-1]] = (cev, c.lam)
    return out


def _returned(fn):
    """The value a function returns: its last `return x`, or a Kotlin expression body."""
    if fn is None:
        return None
    for c in fn.children:
        if c.type == "function_body" and c.named_children and c.named_children[0].type != "block":
            return c.named_children[0]
    rets = [r for r in _walk(fn) if r.type in ("return_statement", "jump_expression", "return_expression") and _fn_of(r) == fn
            and _t(r).startswith("return") and r.named_children]
    return rets[-1].named_children[-1] if rets else None


def _enum_model(name: str) -> str:
    """`Model.CLAUDE_3_HAIKU_20240307` -> claude-3-haiku-20240307; `ChatModel.GPT_4_1_MINI` -> gpt-4.1-mini."""
    s = name.lower().replace("_", "-")
    if s.startswith(("gpt-", "o1", "o3", "o4")):
        s = re.sub(r"(?<=\d)-(?=\d\b)", ".", s)
    return s


# --- the request ------------------------------------------------------------------------------------------------------

class Req:
    """A request's fields as the code builds it: key -> (Ev, node); message entries in order: (role, Ev, node)."""

    def __init__(self):
        self.fields: dict = {}
        self.adds: list = []
        self.cache = False

    def put(self, k: str, ev: Ev, v):
        self.fields[k] = (ev, v)


ADD_ROLE = re.compile(r"^add(System|User|Assistant|Developer|Human|Ai)?Message$|^(system|user|assistant|developer)(Message)?$")


def _read_obj(ev: Ev, n, req: Req, depth: int = 0) -> None:
    """Fields of a request object expression into `req`: builder chains, named arguments, maps, JSON objects, DSL blocks,
    a variable and the builder calls made on it, a repository function that builds it."""
    if n is None or depth > 6 or not ev._tick():
        return
    n = _strip(n)
    if n is None:
        return
    if "cache_control" in _t(n) or "cacheControl" in _t(n) or "CacheControl" in _t(n):
        req.cache = True
    sv = _str_value(n, ev.m.kotlin)
    if sv is not None:
        _read_json_text(ev, n, req)
        return
    if n.type in ("identifier", "simple_identifier"):
        name = _t(n)
        got = ev.lookup(name)
        if got is None:
            return
        if got[0] == "param":
            return
        sev, v = got
        _read_obj(sev, v, req, depth + 1)
        if sev.fn == ev.fn and sev.m is ev.m:
            for c in ev.mutations(name):
                _read_call_field(ev, c, req)
            for k, v in _index_sets(ev, name):
                req.put(k, ev, v)
        return
    if n.type in ("field_access", "navigation_expression"):
        obj = n.child_by_field_name("object") if n.type == "field_access" else (n.named_children[0] if n.named_children else None)
        fld = _t(n.child_by_field_name("field")) if n.type == "field_access" else (_t(n.named_children[-1]) if n.named_children else "")
        if obj is not None and (_t(obj) == "this" or obj.type == "this_expression"):
            got = ev.lookup(fld)
            if got is not None and got[0] != "param":
                _read_obj(got[0], got[1], req, depth + 1)
        return
    if n.type == "lambda_literal":
        _read_block(ev, n, req)
        return
    c = _call(n) if n.type in CALL_TYPES else None
    if c is None:
        return
    # map and JSON literals
    if c.name in ("of", "ofEntries") and _t(c.recv) in ("Map", "ImmutableMap") or c.name in ("mapOf", "mutableMapOf", "hashMapOf", "linkedMapOf"):
        _read_pairs(ev, c, req)
        return
    if c.name in ("buildJsonObject", "jsonObject", "apply", "also", "run", "with") and c.lam is not None:
        if c.recv is not None:
            _read_obj(ev, c.recv, req, depth + 1)
        _read_block(ev, c.lam, req)
        return
    if c.recv is not None and c.name not in ("builder", "newBuilder"):
        if c.name in ("put", "set", "addProperty", "putPOJO", "replace", "putOpt", "add") and len(c.args) == 2:
            _read_obj(ev, c.recv, req, depth + 1)
            k = P.text_of(ev.text(c.args[0][1]))
            if k:
                req.put(_key(k) if not re.search(r"_", k) else k, ev, c.args[1][1])
            return
        if c.name in ("createObjectNode", "JsonObject", "JSONObject"):
            return
        _read_obj(ev, c.recv, req, depth + 1)
        _read_call_field(ev, c, req)
        return
    if c.recv is None and c.name[:1].isupper() or c.new:        # a constructor: named arguments, a JSON string, or a type of the repo
        if c.args and c.args[0][0] is None and len(c.args) == 1 and _str_value(_strip(c.args[0][1]), ev.m.kotlin) is not None:
            _read_json_text(ev, _strip(c.args[0][1]), req)
            return
        for an, av in c.args:
            if an is not None:
                req.put(_key(an), ev, av)
        if c.lam is not None:
            _read_block(ev, c.lam, req)
        return
    if c.recv is None and c.lam is not None:        # `chatCompletionRequest { model = ...; maxTokens = 100 }`
        _read_block(ev, c.lam, req)
        return
    tgt = ev.target(c)
    if tgt is not None:
        sev, fn = tgt
        r = _returned(fn)
        if r is not None:
            _read_obj(sev, r, req, depth + 1)
            # the request is built by a function of the repository handed this function's parameters
            ev.used |= set().union(*(_names_in(a) for _, a in c.args)) & ev.own if c.args else set()


def _index_sets(ev: Ev, name: str) -> list:
    """Kotlin `payload["max_tokens"] = n` on a map variable before the send: (key, value node) pairs."""
    body = _body(_named(ev.fn)) if ev.fn is not None else None
    out, stack = [], [body] if body is not None else []
    while stack:
        n = stack.pop()
        if n.start_byte >= ev.pos:
            continue
        if n.type == "assignment" and n.named_children and n.named_children[0].type == "index_expression":
            ix = n.named_children[0]
            kids = ix.named_children
            if len(kids) == 2 and _t(kids[0]) == name and _str_value(kids[1], ev.m.kotlin) is not None:
                k = P.text_of(ev.text(kids[1]))
                if k:
                    out.append((k if "_" in k else _key(k), n.named_children[-1]))
            continue
        stack.extend(n.children)
    return out


def _read_call_field(ev: Ev, c: Call, req: Req):
    """One builder call: `.maxTokens(n)`, `.addUserMessage(x)`, `.setMaxTokens(n)`, `.messages(list)`."""
    name = c.name
    if name in ("builder", "newBuilder", "build", "toBuilder", "apiKey", "baseUrl", "timeout", "logRequests", "logResponses", "header",
                "putAdditionalHeader", "additionalHeaders", "url", "uri"):
        return
    args = [a for _, a in c.args]
    mm = ADD_ROLE.match(name)
    if mm and args and name not in ("system",):
        role = (mm.group(1) or mm.group(2) or "").lower()
        role = {"human": "user", "ai": "assistant"}.get(role, role)
        if role:
            req.adds.append((role, ev, args[0]))
        else:
            req.adds.append(("msg", ev, args[0]))
        return
    if name in ("addMessages", "addAllMessages") and args:
        req.adds.append(("list", ev, args[0]))
        return
    if name in ("addTool", "addTools", "tools", "functions", "addFunction", "toolSpecifications", "toolCallbacks", "defaultTools",
                "defaultToolCallbacks", "tool"):
        req.put("tools", ev, args[0] if args else c.node)
        return
    if name in ("put", "set", "addProperty", "add", "putPOJO", "replace") and len(args) == 2:
        k = P.text_of(ev.text(args[0]))     # Gson `body.add("options", inner)` too
        if k and not k.isdigit():
            req.put(k if "_" in k else _key(k), ev, args[1])
        return
    if name in ("putArray", "putObject", "withArray", "withObject") and len(args) == 1:
        k = P.text_of(ev.text(args[0]))     # Jackson `body.putArray("input").addObject()`: the key is set, filled in later
        if k and not k.isdigit():
            req.put(k if "_" in k else _key(k), ev, c.node)
        return
    if c.lam is not None and not args:
        return
    if len(args) == 1:
        k = _key(name)
        req.put(k, ev, args[0])
        if k in ("options", "default_options", "generation_config", "config", "chat_options", "default_request_parameters", "parameters"):
            sub = Req()
            _read_obj(ev, args[0], sub)
            for kk, vv in sub.fields.items():
                req.fields.setdefault(kk, vv)
            req.cache = req.cache or sub.cache
    elif len(args) == 0 and name in ("cacheControl",):
        req.cache = True


def _read_pairs(ev: Ev, c: Call, req: Req):
    args = [a for _, a in c.args]
    if c.name in ("of",) and _t(c.recv) in ("Map", "ImmutableMap"):
        for i in range(0, len(args) - 1, 2):
            k = P.text_of(ev.text(args[i]))
            if k:
                req.put(k, ev, args[i + 1])
        return
    for a in args:      # Kotlin `"k" to v`
        a = _strip(a)
        if a is not None and a.type == "infix_expression" and len(a.named_children) == 3 and _t(a.named_children[1]) == "to":
            k = P.text_of(ev.text(a.named_children[0]))
            if k:
                req.put(k, ev, a.named_children[2])


def _read_block(ev: Ev, lam, req: Req):
    """Assignments and `put("k", v)` calls in a Kotlin DSL / apply block."""
    for n in _walk(lam):
        if n.type == "assignment" and _fn_of(n) == lam:
            left = n.named_children[0] if n.named_children else None
            right = n.named_children[-1] if n.named_children else None
            if left is not None and left.type in ("identifier", "simple_identifier"):
                req.put(_key(_t(left)), ev, right)
        elif n.type == "call_expression" and _fn_of(n) == lam:
            c = _call(n)
            if c is not None and c.recv is None and c.name in ("put", "set", "addProperty") and len(c.args) == 2:
                k = P.text_of(ev.text(c.args[0][1]))
                if k:
                    req.put(k, ev, c.args[1][1])
            elif c is not None and c.recv is None and c.name in ("putJsonArray", "putJsonObject") and c.args:
                k = P.text_of(ev.text(c.args[0][1]))
                if k:
                    req.put(k, ev, c.lam or n)
            elif c is not None and c.recv is None and c.name in ("message", "messages", "system", "user", "assistant") and (c.args or c.lam):
                req.adds.append((c.name if c.name in ("system", "user", "assistant") else "msg", ev, c.args[0][1] if c.args else c.lam))


def _read_json_text(ev: Ev, n, req: Req):
    """A request body written as a JSON string (text block / template): its keys, its limit, and its text as one part."""
    parts = ev.text(n)
    s = "".join(p.text if p.kind == P.LIT else "\x00" for p in parts)
    for k in re.findall(r"\"(\w+)\"\s*:", s):
        req.fields.setdefault(k, (ev, n))
    mm = re.search(r"\"(max_tokens|max_completion_tokens|max_output_tokens|maxOutputTokens|num_predict)\"\s*:\s*(\d+)", s)
    if mm:
        req.fields["_cap_value"] = int(mm.group(2))
        req.fields.setdefault(_key(mm.group(1)) if "_" not in mm.group(1) else mm.group(1), (ev, n))
    mm = re.search(r"\"model\"\s*:\s*\"([\w.:/-]+)\"", s)
    if mm:
        req.fields["_model_value"] = mm.group(1)
    if "messages" in s or "contents" in s or "prompt" in s:
        req.fields["_body_parts"] = parts


# --- messages ---------------------------------------------------------------------------------------------------------

def _role_of(text: str) -> str:
    t = text.lower()
    for w, r in ROLE_WORDS:
        if re.search(rf"(?<![a-z]){w}(?![a-z])", t) or re.search(rf"{w}message|{w}_message|messagerole\.{w}|role\.{w}|chatrole\.{w}", t):
            return r
    return ""


def _messages(ev: Ev, n, history: bool = False, depth: int = 0) -> list[P.Message]:
    """A message list or one message, read in order with roles."""
    if n is None or depth > 5 or not ev._tick():
        return []
    n = _strip(n)
    if n is None:
        return []
    if n.type in ("identifier", "simple_identifier"):
        got = ev.lookup(_t(n))
        if got is None or got[0] == "param":
            return [P.Message("history" if history else "user", P.var(_t(n), ev.m.where(n)))]
        sev, v = got
        out = _messages(sev, v, history, depth + 1)
        if sev.fn == ev.fn:
            for c in ev.updates(_t(n), ("add", "addAll", "plusAssign", "addFirst", "addLast")):
                if c.args:
                    loop = any(x.type in ("for_statement", "enhanced_for_statement", "while_statement", "for_expression") for x in _ancestors(c.node))
                    got = _messages(ev.at(c.node.start_byte), c.args[-1][1], history or loop or c.name == "addAll", depth + 1)
                    out += [P.Message("history", [p for x in got for p in x.parts])] if loop else got
        return out
    c = _call(n) if n.type in CALL_TYPES else None
    if c is not None and (c.name in ("mapOf", "mutableMapOf", "hashMapOf", "put", "addProperty") or c.name in ("of", "ofEntries") and
                          _t(c.recv) in ("Map", "ImmutableMap") or c.new and c.name in ("JSONObject", "JsonObject")):
        r = Req()       # a message written as a map / JSON object: {"role": ..., "content": ...}
        _read_obj(ev, n, r)
        if "content" in r.fields:
            role = _role_of(P.text_of(r.fields["role"][0].text(r.fields["role"][1]))) if "role" in r.fields else ""
            cev, cv = r.fields["content"]
            return [P.Message("history" if history else (role or "user"), cev.text(cv))]
    if c is not None and (c.name in ("of", "asList", "listOf", "mutableListOf", "arrayListOf", "listOfNotNull", "buildList") or
                          c.new and re.match(r"^(ArrayList|LinkedList)$", c.name)):
        out = []
        for _, a in c.args:
            out += _messages(ev, a, history, depth + 1)
        return out
    if n.type in ("array_initializer", "collection_literal"):
        return [m for a in n.named_children for m in _messages(ev, a, history, depth + 1)]
    if c is not None:
        txt = _t(n)
        role = _role_of(c.name + " " + " ".join(_t(a) for an, a in c.args if an == "role")) or _role_of(re.sub(r"\(.*", "", txt, flags=re.S))
        if not role:
            role = _role_of(txt[:120])
        content = None
        for an, a in c.args:
            if an in ("content", "text", "message", "parts"):
                content = a
        if content is None:
            plain = [a for an, a in c.args if an is None]
            if c.name in ("of",) and len(plain) == 2:
                content = plain[1]
            elif plain:
                content = plain[-1] if len(plain) > 1 and re.search(r"role|Role|ROLE|\"(system|user|assistant)\"", _t(plain[0])) else plain[0]
        if c.recv is not None and c.name in ("build",):
            r = Req()
            _read_obj(ev, n, r)
            role = _role_of(" ".join(_t(v[1]) for k, v in r.fields.items() if k == "role")) or role
            content = (r.fields.get("content") or r.fields.get("text") or (None, None))[1]
            if content is not None:
                cev = r.fields.get("content", r.fields.get("text"))[0]
                return [P.Message("history" if history else (role or "user"), cev.text(content))]
        if c.name in ("put", "set") or (c.name in ("of", "mapOf") and len(c.args) >= 4):
            r = Req()
            _read_obj(ev, n, r)
            if "content" in r.fields:
                role = _role_of(P.text_of(r.fields["role"][0].text(r.fields["role"][1]))) if "role" in r.fields else role
                cev, cv = r.fields["content"]
                return [P.Message("history" if history else (role or "user"), cev.text(cv))]
        if content is not None:
            inner = _strip(content)
            ic = _call(inner) if inner is not None and inner.type in CALL_TYPES else None
            parts = ev.text(content) if ic is None or ic.name in ("format", "formatted", "toString") or ev.target(ic) is not None or \
                CONFIG_GET.match(ic.name) else [p for x in _messages(ev, content, history, depth + 1) for p in x.parts]
            return [P.Message("history" if history else (role or "user"), parts)]
        return [P.Message("history" if history else (role or "user"), P.unk(txt, ev.m.where(n)))]
    return [P.Message("history" if history else "user", ev.text(n))]


# --- which calls send a request ---------------------------------------------------------------------------------------

def _chain_names(n) -> list[str]:
    """`client.chat().completions().create` -> [client, chat, completions, create] (receivers first)."""
    out = []
    while n is not None:
        c = _call(n) if n.type in CALL_TYPES else None
        if c is not None:
            out.append(c.name)
            n = c.recv
        elif n.type in ("field_access", "navigation_expression"):
            out.append(_t(n.child_by_field_name("field")) if n.type == "field_access" else _t(n.named_children[-1]))
            n = n.child_by_field_name("object") if n.type == "field_access" else n.named_children[0]
        else:
            out.append(_t(n))
            break
    return list(reversed(out))


LC4J_MODEL = re.compile(r"(ChatLanguageModel|ChatModel|StreamingChatLanguageModel|StreamingChatModel|LanguageModel)\b")
SPRING_MODEL = re.compile(r"\b(ChatModel|ChatClient|OpenAiChatModel|AnthropicChatModel|OllamaChatModel|VertexAiGeminiChatModel|"
                          r"AzureOpenAiChatModel|MistralAiChatModel|BedrockProxyChatModel|DeepSeekChatModel)\b")


def _provider_of_type(text: str) -> str:
    if re.search(r"Anthropic|Claude", text):
        return "anthropic"
    if re.search(r"Gemini|VertexAi|GoogleAi|GenerativeModel", text):
        return "gemini"
    return "openai_chat"


def _declared(ev: Ev, name: str) -> str:
    """The declared type of a name: a local, a parameter, a field of the class (either grammar), or its initializer's text."""
    f = ev.named
    for pn, pt in _params(f) if f is not None else []:
        if pn == name:
            return pt
    for ff in [ev.fn, f]:
        for n in _walk(ff) if ff is not None else []:
            if n.type == "local_variable_declaration" and any(_t(d.child_by_field_name("name")) == name for d in n.named_children if d.type == "variable_declarator"):
                ty = _t(n.child_by_field_name("type"))
                if ty != "var":
                    return ty
                d = next(d for d in n.named_children if d.type == "variable_declarator" and _t(d.child_by_field_name("name")) == name)
                return _t(d.child_by_field_name("value"))[:200]
            if n.type == "property_declaration":
                vd = next((c for c in n.named_children if c.type == "variable_declaration"), None)
                if vd is not None and vd.named_children and _t(vd.named_children[0]) == name:
                    return _t(n)[:300]
    cls = _class_of(ev.fn) if ev.fn is not None else None
    for c in [cls] + [a for a in _ancestors(cls) if a.type in CLASS_TYPES] if cls is not None else []:
        for n in _walk(c):
            if n.type == "field_declaration" and any(_t(d.child_by_field_name("name")) == name for d in n.named_children if d.type == "variable_declarator"):
                return _t(n.child_by_field_name("type")) + " " + _t(n)[:200]
            if n.type in ("class_parameter", "property_declaration") and _fn_of(n) is None and re.search(rf"\b(val|var)\s+{re.escape(name)}\b", _t(n)):
                return _t(n)[:300]
        got = _member_in(ev.m, c, name)
        if got is not None:
            return _t(got[1])[:300]
    return ""


def _recv_root(c: Call):
    r = c.recv
    while r is not None and r.type in CALL_TYPES:
        rc = _call(r)
        if rc is None:
            break
        r = rc.recv
    return r


def _api(m: Mod, ev: Ev, c: Call):
    """(api, how, request node or Req, extra) of a call that sends a model request, or None."""
    names = _chain_names(c.node)
    last = c.name
    args = [a for _, a in c.args]
    has = m.sdks
    prev = names[-2] if len(names) >= 2 else ""
    if (has["openai"] or has["anthropic"]) and last in ("create", "createStreaming") and len(args) == 1:
        if prev == "completions" or (prev == "chatCompletions" and has["openai"]):
            return "openai_chat", "sdk", args[0], None
        if prev == "responses":
            return "openai_responses", "sdk", args[0], None
        if prev == "messages" and has["anthropic"]:
            return "anthropic", "sdk", args[0], None
    if has["genai"] and last in ("generateContent", "generateContentStream") and prev == "models" and len(args) >= 2:
        return "gemini", "sdk", None, args
    if has["vertex"] and last in ("generateContent", "generateContentStream", "sendMessage") and len(args) >= 1:
        return "gemini", "sdk", None, args
    if has["aallam"] and last in ("chatCompletion", "chatCompletions", "completion", "completions") and len(args) >= 1 and c.recv is not None:
        return "openai_chat", "sdk", args[0], None
    if has["theokanning"] and last in ("createChatCompletion", "streamChatCompletion") and len(args) == 1:
        return "openai_chat", "sdk", args[0], None
    if has["azure"] and last in ("getChatCompletions", "getChatCompletionsStream") and len(args) == 2:
        return "openai_chat", "sdk", args[1], None
    if has["spring"] and last in ("chatCompletionEntity", "chatCompletionStream") and len(args) in (1, 2) and c.recv is not None:
        return "openai_chat", "sdk", args[0], None      # Spring AI's low-level `OpenAiApi`: the request record handed as is
    if has["spring"] and last in ("call", "stream") and "prompt" in names[:-1]:
        return "spring", "sdk", None, None
    if has["spring"] and last in ("call", "stream") and not args and names[:1] and re.fullmatch(r"\w+", names[0]):
        got = ev.lookup(names[0])       # `var spec = client.prompt().system(s); ...; spec.user(u).stream().content()`
        if got is not None and got[0] != "param" and got[1] is not None and re.search(r"\.prompt\s*\(", _t(got[1])):
            return "spring", "sdk", None, None
    if (has["spring"] or has["lc4j"] or STORE_USE.search(m.src)) and c.recv is not None and args:
        got = _embed_api(m, ev, c, last, args)
        if got is not None:
            return got
    if has["spring"] and last in ("call", "stream") and len(args) == 1 and c.recv is not None:
        root = _recv_root(c)
        decl = _declared(ev, _t(root).replace("this.", "")) if root is not None else ""
        if root is not None and (SPRING_MODEL.search(decl or "") or
                                 # a chat model handed back by a factory (`val model = svc.getChatModel(id)`) sent a `Prompt`
                                 re.search(r"(?i)chatmodel", decl or "") and re.match(r"(?:new\s+)?Prompt\s*\(", _t(args[0]))):
            return "spring_model", "sdk", args[0], None
    if has["lc4j"] and last in ("chat", "generate", "doChat") and args and c.recv is not None:
        root = _recv_root(c)
        rt = _t(root).replace("this.", "") if root is not None else ""
        decl = _declared(ev, rt) if root is not None and root.type in ("identifier", "simple_identifier", "field_access", "navigation_expression") else ""
        if LC4J_MODEL.search(decl) or re.search(r"\w+ChatModel\.builder\(\)|ChatModel\b", decl) or (c.recv is not None and re.search(r"ChatModel\.builder\(\)", _t(c.recv))):
            return "lc4j", "sdk", root, decl
    return _http_api(m, ev, c)


# Spring AI / LangChain4j embedding models, and Spring AI vector stores, which embed the documents they are handed on
# `add` / `accept` (PgVectorStore, SimpleVectorStore, ...) and the query on `similaritySearch`.
EMBED_MODEL = re.compile(r"\b\w*EmbeddingModel\b")
EMBED_CALLS = ("embed", "embedAll", "embedForResponse", "call")
VECTOR_STORE = re.compile(r"\b\w*VectorStore\b(?!\w)")
STORE_CALLS = ("add", "accept", "similaritySearch")
# a store handed out by a repository getter (`vectorStoreService.getVectorStore().add(docs)`), read in a file with no Spring AI import
STORE_USE = re.compile(r"\bget\w*VectorStore\s*\(\s*\)\s*\.\s*(?:add|accept|similaritySearch)\s*\(")
# Spring AI's query transformers and expander that send a chat request per query (through the ChatClient they are built with)
RAG_LLM = re.compile(r"\b(?:Rewrite|Compression|Translation)QueryTransformer\b|\bMultiQueryExpander\b")


def _implements(fn, rx: str) -> bool:
    """The class around `fn` (a named class, a Java anonymous class or a Kotlin `object :`) implements or extends a type
    matching `rx` (its header, before the body)."""
    for a in _ancestors(fn) if fn is not None else []:
        if a.type in ("object_creation_expression", "object_literal") and any(c.type in ("class_body",) for c in a.children):
            body = next(c for c in a.children if c.type == "class_body")
            return bool(re.search(rx, _t(a)[:body.start_byte - a.start_byte]))
        if a.type in ("class_declaration", "object_declaration", "enum_declaration", "record_declaration"):
            body = next((c for c in a.children if c.type in ("class_body", "enum_class_body", "enum_body")), None)
            head = _t(a)[:(body.start_byte - a.start_byte) if body is not None else 400]
            return bool(re.search(r"(?:implements|extends|:)[^{]*" + rx, head))
    return False


def _spring_repo(repo) -> bool:
    if not hasattr(repo, "_spring_ai"):
        repo._spring_ai = any(SDK["spring"].search(t) for t in repo.texts.values())
    return repo._spring_ai


def _embed_api(m: Mod, ev: Ev, c: Call, last: str, args: list):
    root = _recv_root(c)
    rt = _t(root).replace("this.", "") if root is not None else ""
    plain = root is not None and root.type in ("identifier", "simple_identifier", "field_access", "navigation_expression")
    decl = (_declared(ev, rt) or "") if plain and re.fullmatch(r"[\w.]+", rt) else ""
    recv = _t(c.recv).strip()
    if last in EMBED_CALLS and (EMBED_MODEL.search(decl) or not decl and re.search(r"(?i)embeddingmodel\w*\s*(?:\([^()]*\))?$", recv)):
        a0 = _t(args[0])
        if last == "call" and not re.search(r"EmbeddingRequest", a0 + (_declared(ev, a0) if re.fullmatch(r"\w+", a0) else "")):
            return None
        return "embeddings", "sdk", args[0], "embed_model"
    if not (m.sdks["spring"] or STORE_USE.search(m.src) and _spring_repo(m.repo)):
        return None
    if last in STORE_CALLS and (VECTOR_STORE.search(decl) or re.search(r"(?i)\bget\w*VectorStore\s*\(\s*\)$|^\w*[vV]ectorStore$", recv)):
        if re.search(r"\b(?:List|Collection|Iterable|Set)<|\bmutableListOf\b|\bArrayList\b", decl):
            return None     # a list of stores held by the code, not a store
        return "embeddings", "sdk", args[0], "vector_store"
    if last in ("transform", "expand") and len(args) == 1:
        own = _class_of(ev.fn) if ev.fn is not None else None
        built = _t(own) if own is not None else ""
        if RAG_LLM.search(decl) or re.search(r"\bQuery(?:Transformer|Expander)\b", decl) and RAG_LLM.search(built):
            return "spring", "sdk", None, "rag_query"
        if re.search(r"\bQueryExpander\b", decl) and not any(re.search(r"(?:implements|:)\s*[\w\s,<>.]*\bQueryExpander\b", t)
                                                           for t in m.repo.texts.values()):
            return "spring", "sdk", None, "rag_query"     # an injected expander: Spring AI's only one is MultiQueryExpander
    return None


def _http_api(m: Mod, ev: Ev, c: Call):
    last, args = c.name, [a for _, a in c.args]
    names = _chain_names(c.node)
    url = body = None
    if last in ("post", "POST") and len(args) == 1 and ("url" in names or "uri" in names or "newBuilder" in names or "Builder" in names):
        body = args[0]       # OkHttp `.url(u).post(body)`, java.net.http `.uri(u).POST(publisher)`
        url = _chain_arg(c.node, ("url", "uri"))
    elif last in ("bodyValue", "body", "syncBody") and len(args) == 1 and "post" in names:
        body, url = args[0], _chain_arg(c.node, ("uri", "url"))
    elif last in ("postForObject", "postForEntity", "postForLocation") and len(args) >= 2:
        url, body = args[0], args[1]
    elif last == "exchange" and len(args) >= 3 and "POST" in _t(args[1]):
        url, body = args[0], args[2]
    elif last in ("post", "preparePost") and c.lam is not None and args:
        url = args[0]       # Ktor `client.post(url) { setBody(b) }`, `client.preparePost(url) { .. }.execute { .. }`
        for cc in _calls(c.lam):
            if cc.name == "setBody" and cc.args:
                body = cc.args[0][1]
        if body is None:
            return None
    elif last in CONN_WRITES and args:
        got = _conn_write(ev, c)        # HttpURLConnection: the body written to the connection's output stream
        if got is None:
            return None
        body, url = got
    elif HELPER_POST.match(last) and len(args) >= 2:
        got = _helper_post(ev, args)    # the repository's own `post(url, headers, json, timeout)` / `post("/chat/completions", body)`
        if got is None:
            return None
        url, body = got
    else:
        return None
    u = _url_text(ev, url) if url is not None else ""
    if body is not None:
        b = _strip(body)
        if b is not None and b.type in ("identifier", "simple_identifier"):
            got = ev.lookup(_t(b))      # `RequestBody rb = RequestBody.create(gson.toJson(obj), JSON); ... .post(rb)`
            v = _strip(got[1]) if got is not None and got[0] != "param" and got[0].fn == ev.fn and got[1] is not None else None
            vc = _call(v) if v is not None and v.type in CALL_TYPES else None
            if vc is not None and vc.name in BODY_WRAPS:
                body = b = v
        bc = _call(b) if b is not None and b.type in CALL_TYPES else None
        while bc is not None and bc.name in ("create", "ofString", "toRequestBody", "toRequestBodyOrNull", "fromValue", "just", "writeValueAsString",
                                             "toJson", "encodeToString", "HttpEntity", "toString", "fromPublisher", "noBody") and bc.args:
            body = bc.args[0][1] if bc.name not in ("create",) or len(bc.args) == 1 else next((a for _, a in bc.args if "MediaType" not in _t(a) and
                                                                                               "JSON" not in _t(a) and "mediaType" not in _t(a)), bc.args[-1][1])
            if bc.name in ("writeValueAsString", "toJson", "encodeToString") and len(bc.args) == 2:
                body = bc.args[1][1]
            b = _strip(body)
            bc = _call(b) if b is not None and b.type in CALL_TYPES else None
            if bc is not None and bc.name == "toString" and bc.recv is not None and not bc.args:
                body = bc.recv
                break
        if bc is not None and bc.name in ("toRequestBody", "toString") and bc.recv is not None and not bc.args:
            body = bc.recv
    api = next((a for rx, a in ENDPOINTS if rx.search(u)), "") or ("embeddings" if EMBED_PATH.search(u) else "")
    req = Req()
    _read_obj(ev, body, req)
    keys = set(req.fields)
    if not api and body is not None and _strip(body) is not None and _strip(body).type in ("identifier", "simple_identifier"):
        # a base URL from settings plus a model API's path (`"$base/messages"`, `"${base}responses"`), sent with a typed
        # request object (`request: MessageRequest`): the path and the body's declared type together say it is one
        mm = SHARED_TAIL.search(u)
        if mm and MODEL_DTO.search(_declared(ev, _t(_strip(body)))):
            api = "anthropic" if mm.group(1) == "messages" else "openai_responses"
    if not api and HELPER_POST.match(last) and "input" in keys and not keys & {"messages", "contents", "prompt"} and _embed_fn(ev):
        api = "embeddings"
    if not api:
        if not (keys & {"messages", "contents", "prompt", "input"} and keys & set(CAP_KEYS + ("model", "max_output_tokens", "generation_config"))):
            return None
        api = "anthropic" if "system" in keys and "messages" in keys and "anthropic" in (u + m.src[:3000]).lower() else \
            "gemini" if "contents" in keys else "openai_responses" if "input" in keys and "messages" not in keys else "openai_chat"
    return api, "http", req, u


CONN_WRITES = ("write", "writeBytes", "print", "println")
# A repository's own POST helper (`transport.post(url, headers, json, timeoutMs)`, `post("/chat/completions", body, timeout)`):
# the URL is one argument, the request body another. Read only when the URL names a model API's path, or the body reads as a
# model request (messages/contents/prompt/input with a model or a cap).
HELPER_POST = re.compile(r"(?:do|send|http|execute)?[pP]ost(?:J[sS][oO][nN]|ForJson|Request)?$")
MODEL_PATH = re.compile(r"/chat/completions\b|/v1/messages\b|/messages\b|/responses\b|/api/(?:chat|generate|embed)\b|/embeddings\b|"
                        r":(?:stream)?[gG]enerateContent\b|/v1/completions\b")
EMBED_PATH = re.compile(r"/embeddings\b|/api/embed\b|:(?:batchEmbedContents|embedContent)\b")


def _embed_fn(ev: Ev) -> bool:
    top = _named(ev.fn) if ev.fn is not None else None
    return bool(top is not None and re.search(r"(?i)embed", _fn_name(top) or ""))


def _unwrap_body(ev: Ev, a):
    """The object a JSON body string is written from: `json` held from `mapper.writeValueAsString(payload)`, `gson.toJson(x)`,
    `Json.encodeToString(s, x)`, `RequestBody.create(x, JSON)` -> `payload`."""
    for _ in range(4):
        b = _strip(a)
        if b is not None and b.type in ("identifier", "simple_identifier"):
            got = ev.lookup(_t(b))
            v = _strip(got[1]) if got is not None and got[0] != "param" and got[0].fn == ev.fn and got[1] is not None else None
            vc = _call(v) if v is not None and v.type in CALL_TYPES else None
            if vc is None or vc.name not in BODY_WRAPS + ("toString",):
                return a
            b = v
        bc = _call(b) if b is not None and b.type in CALL_TYPES else None
        if bc is None or bc.name not in BODY_WRAPS + ("toString",):
            return a
        if bc.name == "toString" or not bc.args:
            if bc.recv is None:
                return a
            a = bc.recv
            continue
        xs = [x for _, x in bc.args if not re.search(r"MediaType|JSON\b|mediaType|serializer\(", _t(x))]
        a = xs[-1] if xs else bc.args[-1][1]
    return a


def _helper_post(ev: Ev, args: list):
    """(url node, body node) of a call to a repository's own POST helper, or None."""
    url = None
    for a in args:
        if MODEL_PATH.search(_url_text(ev, a)):
            url = a
            break
    for a in args:
        if a is url:
            continue
        a = _unwrap_body(ev, a)
        r = Req()
        _read_obj(ev, a, r)
        keys = set(r.fields)
        if url is None and not keys & {"messages", "contents", "prompt"} and not _embed_fn(ev):
            continue        # `{model, input}` to an unnamed URL: a Responses request or an embedding, said only by the URL
        if keys & {"messages", "contents", "prompt", "input"} and (url is not None or keys & set(CAP_KEYS + ("model",))):
            return url, a
    if url is not None:     # a JSON string written by hand (`StringBuilder` appends): the body argument by its name
        for a in args:
            if a is not url and re.fullmatch(r"(?i)\w*(?:json|body|payload)\w*", _t(_strip(a) or a)):
                return url, a
    return None
OUT_STREAM = re.compile(r"(\w+)\s*\.\s*(?:outputStream|getOutputStream\s*\(\s*\))")
BYTES = ("toByteArray", "getBytes", "encodeToByteArray", "toString", "toJSONString")


def _conn_write(ev: Ev, c: Call):
    """(body, url node or None) of a write to an HttpURLConnection's output stream: `conn.outputStream.use { it.write(
    body.toString().toByteArray()) }`, `conn.getOutputStream().write(b.getBytes(UTF_8))`, a writer or stream held in a
    local (`OutputStreamWriter(conn.outputStream)`, try-with-resources); the URL from `URL(u).openConnection()`."""
    stream = c.recv
    if stream is None:
        return None
    st = _t(stream)
    if not OUT_STREAM.search(st):
        name = _t(_strip(stream))
        got = ev.lookup(name) if re.fullmatch(r"\w+", name) else None
        if got is not None and got[0] != "param" and got[1] is not None:
            st = _t(got[1])
        else:
            lam = next((a for a in _ancestors(c.node) if a.type in ("lambda_literal", "lambda_expression")), None)
            outer = lam.parent if lam is not None else None
            while outer is not None and outer.type not in CALL_TYPES:
                outer = outer.parent
            oc = _call(outer) if outer is not None else None
            fn = _fn_of(c.node)
            m = re.search(rf"\b{re.escape(name)}\s*=\s*([^;\n]*)", _t(fn)) if fn is not None and name and name != "it" else None
            st = _t(oc.recv) if oc is not None and oc.recv is not None and oc.name in ("use", "apply", "also", "run", "let") else \
                (m.group(1) if m else "")
        if not OUT_STREAM.search(st):
            return None
    conn = OUT_STREAM.search(st).group(1)
    body = c.args[0][1]
    for _ in range(4):
        b = _strip(body) if body is not None else None
        bc = _call(b) if b is not None and b.type in CALL_TYPES else None
        if bc is None or bc.name not in BYTES or bc.recv is None:
            break
        body = bc.recv
    url = None
    got = ev.lookup(conn)
    if got is not None and got[0] != "param" and got[1] is not None:
        oc = next((x for x in _calls(got[1]) if x.name == "openConnection"), None)
        r = _strip(oc.recv) if oc is not None else None
        for _ in range(2):
            if r is not None and r.type in ("identifier", "simple_identifier"):
                g = got[0].lookup(_t(r))
                r = _strip(g[1]) if g is not None and g[0] != "param" and g[1] is not None else r
            rc = _call(r) if r is not None and r.type in CALL_TYPES else None
            if rc is not None and rc.name == "toURL" and rc.recv is not None:
                r = _strip(rc.recv)
                continue
            if rc is not None and rc.name in ("URL", "URI", "create") and rc.args:
                r = rc.args[0][1]
            break
        url = r
    return body, url


def _chain_arg(n, names: tuple) -> object:
    while n is not None and n.type in CALL_TYPES:
        c = _call(n)
        if c is None:
            return None
        if c.name in names and c.args:
            return c.args[0][1]
        n = c.recv
    return None


def _url_text(ev: Ev, n) -> str:
    parts = ev.text(n)
    s = "".join(p.text if p.kind == P.LIT else f"{{{p.text}}}" for p in parts)
    return s + " " + _t(n)


# --- reading the request ----------------------------------------------------------------------------------------------

def _request(ev: Ev, c: Call, got) -> dict:
    api, how, obj, extra = got
    req = obj if isinstance(obj, Req) else Req()
    model_node, model_ev = None, ev
    stream = bool(re.search(r"Stream|stream|chatCompletions$", c.name)) and c.name not in ("create",) or c.name in ("createStreaming",)
    msgs: list[P.Message] = []
    if api == "gemini" and how == "sdk":
        args = extra or []
        if c.name != "sendMessage" and len(args) >= 2:
            model_node = args[0]
            if len(args) >= 3:
                _read_obj(ev, args[2], req)
            sysi = req.fields.get("system_instruction")
            if sysi is not None:
                msgs.append(P.Message("system", [p for x in _messages(sysi[0], sysi[1]) for p in x.parts]))
            msgs += [P.Message("user", ev.text(args[1]))] if _str_like(ev, args[1]) else _messages(ev, args[1])
        else:
            root = _recv_root(c)
            if root is not None:
                _read_obj(ev, root, req)
            msgs += [P.Message("user", ev.text(args[0]))] if args else []
    elif extra in ("embed_model", "vector_store", "rag_query"):
        if extra == "rag_query":    # the transformer's own prompt template, sent through its ChatClient: the query is the input
            api = "spring_model"
            if _str_like(ev, c.args[0][1]):
                msgs.append(P.Message("user", ev.text(c.args[0][1])))
        else:
            _read_obj(ev, obj, req)
            # the texts embedded come from the function's parameters: its callers send them (`new EmbeddingRequest(texts, o)`)
            ev.used |= {x for x in _names_in(obj) if x in ev.own and x not in ev.bind}
            if _str_like(ev, obj):
                req.put("input", ev, obj)
        stream = False
    elif api == "spring":
        _spring(ev, c, req)
        stream = c.name == "stream"
        for role, rev, v in req.adds:
            msgs.append(P.Message(role if role in ("system", "user", "assistant") else "user", rev.text(v)))
    elif api == "spring_model":
        _read_obj(ev, obj, req)
        api = _provider_of_type(_declared(ev, _t(_recv_root(c)).replace("this.", "")))
        stream = c.name == "stream"
        msgs += _messages(ev, obj)
    elif api == "lc4j":
        root, decl = obj, extra
        if root is not None:
            _read_obj(ev, root, req)
            if root.type in ("identifier", "simple_identifier", "field_access", "navigation_expression"):
                _model_builder(ev, _t(root).replace("this.", ""), req)
        api = _provider_of_type(decl + " " + _t(c.recv) + " " + " ".join(_t(v[1]) for k, v in req.fields.items() if k == "_type"))
        stream = bool(re.search(r"Streaming", decl + _t(c.recv)))
        for _, a in c.args:
            if _str_like(ev, a):
                msgs.append(P.Message("user", ev.text(a)))
            else:
                r2 = Req()
                _read_obj(ev, a, r2)
                if "messages" in r2.fields:
                    msgs += _messages(*r2.fields["messages"])
                    for k, v in r2.fields.items():
                        req.fields.setdefault(k, v)
                else:
                    msgs += _messages(ev, a)
    else:
        if obj is not None and not isinstance(obj, Req):
            _read_obj(ev, obj, req)
    for sub in ("generation_config", "config", "options", "parameters", "default_request_parameters"):
        if sub in req.fields and api not in ("gemini",) or sub == "generation_config" and sub in req.fields:
            sev, sv = req.fields[sub]
            r2 = Req()
            _read_obj(sev, sv, r2)
            for k, v in r2.fields.items():
                req.fields.setdefault(k, v)
    f = req.fields
    tools = f.get("tools")
    if tools is not None and tools[1] is not None:
        msgs.insert(0, P.Message("tools", tools[0].text(tools[1]) if _str_like(tools[0], tools[1]) else P.same(_t(tools[1])[:80])))
    if api in ("anthropic",) and "system" in f:
        msgs.append(P.Message("system", [p for x in _messages(*f["system"]) for p in x.parts]))
    if api == "openai_responses":
        if "instructions" in f:
            msgs.append(P.Message("system", f["instructions"][0].text(f["instructions"][1])))
        if "input" in f:
            iev, iv = f["input"]
            msgs += [P.Message("user", iev.text(iv))] if _str_like(iev, iv) else _messages(iev, iv)
    if api in ("anthropic", "openai_chat") and "messages" in f:
        msgs += _messages(*f["messages"])
    elif api == "gemini" and how == "http" and "contents" in f:
        if "system_instruction" in f or "systemInstruction" in f:
            si = f.get("system_instruction") or f.get("systemInstruction")
            msgs.append(P.Message("system", [p for x in _messages(*si) for p in x.parts]))
        msgs += _messages(*f["contents"])
    elif "prompt" in f and not msgs:
        msgs.append(P.Message("user", f["prompt"][0].text(f["prompt"][1])))
    if api != "spring":
        for role, rev, v in req.adds:
            if role == "list":
                msgs += _messages(rev, v)
            elif role == "msg":
                msgs += _messages(rev, v)
            else:
                msgs.append(P.Message(role, rev.text(v) if _str_like(rev, v) else [p for x in _messages(rev, v) for p in x.parts]))
    if "_body_parts" in f and not msgs:
        msgs.append(P.Message("user", f["_body_parts"]))
    msgs = _order(msgs)
    if model_node is None and "model" in f:
        model_ev, model_node = f["model"]
    model = ""
    if model_node is not None:
        mp = model_ev.text(model_node, model=True)
        model = P.text_of(mp) if mp and P.static(mp) else ""
        if model.startswith(("{", "[")):
            model = ""
    model = model or f.get("_model_value", "")
    if not model and api == "gemini" and how == "http":
        mm = GEMINI_URL_MODEL.search(extra or "")
        model = mm.group(1) if mm else ""
    cap_key = next((k for k in CAP_KEYS if k in f), "")
    cap = f.get("_cap_value") if "_cap_value" in f else (f[cap_key][0].int_of(f[cap_key][1]) if cap_key else None)
    struct = [k for k in STRUCT_KEYS if k in f and not (k == "tool_choice" and re.search(r"(?i)\b(auto|none)\b", _t(f[k][1])))]
    rmt = f.get("response_mime_type")
    if rmt is not None and "json" in (P.text_of(rmt[0].text(rmt[1])) + _t(rmt[1])).lower():
        struct.append("response_mime_type")
    if "format" in f and re.search(r"json|\{", _t(f["format"][1]) + P.text_of(f["format"][0].text(f["format"][1])), re.I):
        struct.append("format")
    if "stream" in f and P.text_of(f["stream"][0].text(f["stream"][1])) == "true":
        stream = True
    if how == "http" and c.lam is not None and re.search(r"\bEventStream\b|text/event-stream", _t(c.lam)):
        stream = True       # Ktor `accept(ContentType.Text.EventStream)`: the reply is read as server-sent events
    tkeys = [k for k in THINK_KEYS if k in f]
    thinking = [k for k in tkeys if not THINK_OFF.search(_t(f[k][1])) and not THINK_OFF.search(P.text_of(f[k][0].text(f[k][1])))]
    cache = req.cache or any("cache_control" in _t(v[1]) or "cacheControl" in _t(v[1]) or "CacheControl" in _t(v[1])
                             for v in f.values() if isinstance(v, tuple) and len(v) == 2 and hasattr(v[1], "type"))
    sdk_parse = any(k in f and re.search(r"\.class\b|::class|^[a-z]\w*$", _t(f[k][1])) and
                    (re.search(r"\.class\b|::class", _t(f[k][1])) or re.search(r"\bClass<", _declared(f[k][0], _t(f[k][1]))))
                    for k in ("output_config", "response_format", "output_format", "text"))
    api_out = {"spring": "openai_chat", "spring_model": "openai_chat", "lc4j": "openai_chat"}.get(api, api)
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key), "structured": struct, "stream": stream,
            "thinking": thinking, "thinking_off": bool(tkeys) and not thinking, "schema": None, "cache_control": cache, "api": api_out,
            "sdk_parse": sdk_parse}


def _order(msgs: list[P.Message]) -> list[P.Message]:
    """Tools, then system, then the conversation: the order a provider receives them."""
    rank = {"tools": 0, "system": 1, "developer": 1}
    return sorted(msgs, key=lambda x: rank.get(x.role, 2))


def _str_like(ev: Ev, n) -> bool:
    """A value that is text (a literal, a template, a concatenation, a String-typed name), not a message object."""
    n = _strip(n)
    if n is None:
        return False
    if _str_value(n, ev.m.kotlin) is not None or n.type == "binary_expression":
        return True
    if n.type in ("identifier", "simple_identifier"):
        d = _declared(ev, _t(n))
        if re.search(r"^\s*(final\s+)?(String|CharSequence)\b|:\s*String\b|^\s*\"|StringBuilder|\.toString\(\)|\.formatted\(|String\.format", d):
            return True
        got = ev.lookup(_t(n))
        if got is not None and got[0] != "param":
            return _str_like(got[0], got[1])
        return False
    if n.type in CALL_TYPES:
        c = _call(n)
        return c is not None and c.name in ("format", "formatted", "toString", "trimIndent", "trim", "join", "buildString", "joinToString", "replace")
    if n.type in ("field_access", "navigation_expression"):
        return bool(re.search(r"(?i)text|prompt|query|content|message|question|input", _t(n).split(".")[-1]))
    return False


def _spring(ev: Ev, c: Call, req: Req):
    """A Spring AI ChatClient chain: `.prompt()` / `.prompt(x)`, `.system(..)`, `.user(..)`, `.messages(..)`, `.options(..)`;
    and the builder of the ChatClient (`defaultSystem`, `defaultOptions`) when the repository has one."""
    n = c.recv
    calls = []
    while n is not None and n.type in CALL_TYPES:
        cc = _call(n)
        if cc is None:
            break
        calls.append(cc)
        n = cc.recv
    for cc in reversed(calls):
        args = [a for _, a in cc.args]
        if cc.name in ("system", "user") and args:
            a = args[0]
            if _strip(a) is not None and _strip(a).type in ("lambda_expression", "lambda_literal"):
                inner = next((x for x in _calls(_strip(a)) if x.name == "text" and x.args), None)
                a = inner.args[0][1] if inner is not None else a
            req.adds.append((cc.name, ev, a))
        elif cc.name == "prompt" and args:
            if _str_like(ev, args[0]):
                req.adds.append(("user", ev, args[0]))
            else:
                req.put("messages", ev, args[0])
        elif cc.name == "messages" and args:
            req.put("messages", ev, args[0])
        elif cc.name in ("options",) and args:
            _read_call_field(ev, cc, req)
        elif cc.name in ("tools", "toolCallbacks", "functions"):
            req.put("tools", ev, args[0] if args else cc.node)
    full = c.node
    while full.parent is not None and full.parent.type in CALL_TYPES + ("navigation_expression",):
        pc = _call(full.parent) if full.parent.type in CALL_TYPES else None
        if pc is not None and pc.recv is not None and pc.recv != full and full.parent.type != "call_expression":
            break
        full = full.parent
        if pc is not None and pc.name in ("entity", "responseEntity"):
            req.put("entity", ev, full)
    # the ChatClient's defaults, from its builder in the repository (one builder: the one this client is)
    defaults = [(mm, x) for mm, x in _client_builders(ev.m.repo)]
    if len(defaults) == 1:
        mm, b = defaults[0]
        bev = Ev(mm, _fn_of(b), b.end_byte, None, ev.steps, ev.depth + 1)
        for cc in _chain_calls(b):
            args = [a for _, a in cc.args]
            if cc.name == "defaultSystem" and args:
                req.adds.insert(0, ("system", bev, args[0]))
            elif cc.name in ("defaultOptions",) and args:
                sub = Req()
                _read_obj(bev, args[0], sub)
                for k, v in sub.fields.items():
                    req.fields.setdefault(k, v)
            elif cc.name in ("defaultTools", "defaultToolCallbacks", "defaultFunctions") and args:
                req.fields.setdefault("tools", (bev, args[0]))


def _chain_calls(n) -> list:
    out = []
    while n is not None and n.type in CALL_TYPES:
        c = _call(n)
        if c is None:
            break
        out.append(c)
        n = c.recv
    return list(reversed(out))


def _client_builders(repo: Repo) -> list:
    key = "_spring_builders"
    if not hasattr(repo, key):
        out = []
        for rel, src in repo.texts.items():
            if "ChatClient" not in src or "builder" not in src:
                continue
            m = repo.mod(rel)
            if m is None:
                continue
            for c in _calls(m.tree.root_node):
                if c.name == "build" and any(x.name in ("defaultSystem", "defaultOptions", "defaultTools", "defaultAdvisors") for x in _chain_calls(c.node)) \
                        and re.search(r"ChatClient\s*\.\s*builder|\.mutate\(\)|chatClientBuilder|builder", _t(c.node)):
                    out.append((m, c.node))
        setattr(repo, key, out)
    return getattr(repo, key)


def _model_builder(ev: Ev, name: str, req: Req):
    """A LangChain4j chat model held in a field built elsewhere in the class (`this.model = OpenAiChatModel.builder()...`)."""
    got = ev.lookup(name)
    if got is not None and got[0] != "param":
        sev, v = got
        req.fields.setdefault("_type", (sev, v))


# --- what the code does with the reply --------------------------------------------------------------------------------

def _full(n):
    """The expression the sending call is the start of: `x.call().content()`, `resp.choices().get(0)...`."""
    full = n
    tail = []
    while full.parent is not None:
        p = full.parent
        if p.type == "method_invocation" and p.child_by_field_name("object") == full:
            tail.append(_t(p.child_by_field_name("name")))
            full = p
        elif p.type == "navigation_expression" and p.named_children and p.named_children[0] == full:
            tail.append(_t(p.named_children[-1]))
            full = p
        elif p.type == "call_expression" and p.children and p.children[0] == full:
            full = p
        elif p.type in ("parenthesized_expression", "unary_expression", "postfix_expression"):
            full = p
        else:
            break
    return full, tail


def _target_of(full) -> str:
    p = full.parent
    for _ in range(8):      # the value of an `if` / `when` / `try` branch is the value of the whole expression
        if p is None:
            return ""
        if p.type in ("control_structure_body", "when_entry", "ternary_expression") or \
                p.type in ("block", "statements") and p.parent is not None and p.parent.type in ("control_structure_body", "if_expression",
                                                                                                "when_entry", "try_expression") \
                and [k for k in p.named_children if "comment" not in k.type][-1:] == [full]:
            full, p = p, p.parent
            continue
        if p.type in ("if_expression", "when_expression", "try_expression"):
            full, p = p, p.parent
            continue
        break
    if p is None:
        return ""
    if p.type == "variable_declarator":
        return _t(p.child_by_field_name("name"))
    if p.type == "property_declaration":
        vd = next((c for c in p.named_children if c.type == "variable_declaration"), None)
        return _t(vd.named_children[0]) if vd is not None and vd.named_children else ""
    if p.type in ("assignment_expression", "assignment"):
        left = p.child_by_field_name("left") or (p.named_children[0] if p.named_children else None)
        return _t(left).replace("this.", "")
    return ""


def _text_names(fn, start: int, seeds: set[str]) -> set[str]:
    names = {x for x in seeds if x}
    body = _body(_named(fn)) if fn is not None else None
    if body is None:
        return names
    stmts = []
    for n in _walk(body):
        if n.start_byte < start:
            continue
        if n.type == "variable_declarator":
            stmts.append((_t(n.child_by_field_name("name")), _t(n.child_by_field_name("value"))))
        elif n.type == "property_declaration":
            vd = next((c for c in n.named_children if c.type == "variable_declaration"), None)
            if vd is not None and vd.named_children:
                stmts.append((_t(vd.named_children[0]), _t(n)))
        elif n.type in ("assignment_expression", "assignment"):
            left = n.child_by_field_name("left") or (n.named_children[0] if n.named_children else None)
            stmts.append((_t(left), _t(n.child_by_field_name("right") or (n.named_children[-1] if n.named_children else None))))
        elif n.type in ("enhanced_for_statement", "for_statement"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                stmts.append((_t(nm), _t(n.child_by_field_name("value"))))
    for _ in range(4):
        grew = False
        for lh, rt in stmts:
            if lh and lh not in names and re.match(r"^\w+$", lh) and any(re.search(rf"\b{re.escape(x)}\b", rt) for x in names):
                names.add(lh)
                grew = True
        if not grew:
            break
    return names


def _finish_checked(text: str) -> bool:
    """Why the reply stopped is tested: compared (`==`, `.equals`, `when`, `switch`), with a cut reason in sight, or kept in
    a variable that is then tested."""
    if P.finish_checked(text, FINISH):
        return True
    kept = set()
    for line in text.splitlines():
        if not FINISH.search(line):
            continue
        if re.search(r"==|!=|\.equals\(|\bif\b|\bwhen\b|\bswitch\b|\bcase\b|\bis\s|\.(isLength|isMaxTokens)\(", line) and \
                not re.search(r"^\s*(log|LOG|logger|Log)\.|println|\.(info|debug|warn|trace)\(", line):
            return True
        mm = re.match(r"\s*(?:final\s+)?(?:[\w.<>]+\s+|val\s+|var\s+)?(\w+)\s*=", line)
        if mm:
            kept.add(mm.group(1))
    for k in kept:
        for line in text.splitlines():
            if re.search(rf"\b{re.escape(k)}\b", line) and re.search(r"==|!=|\.equals\(|\bif\b|\bwhen\b|\bswitch\b", line) and CUT_WORD.search(line):
                return True
    return False


def _is_json_call(c: Call) -> bool:
    nm = c.name
    full = (_t(c.recv) + "." if c.recv is not None else "") + nm
    if c.new and nm in ("JSONObject", "JSONArray", "JsonObject"):
        return True
    if JSON_CALL.search(nm) or JSON_CALL.search(full):
        return True
    return J.is_json_call(full) and not re.search(r"(?i)tojson|writeValue|encode|stringify|serialize", nm)


def _parses(m: Mod, fn, start: int, names: set[str], text_tail: bool, full) -> list:
    """Calls after `start` (or around the request itself) that parse the reply's text as JSON."""
    body = _body(_named(fn)) if fn is not None else None
    out = []
    if body is None:
        return out
    for c in _calls(body):
        if c.node.start_byte < full.start_byte and c.node.end_byte < full.end_byte or not c.args and not c.new:     # after it, or around it
            continue
        if not c.args:
            continue
        a0 = c.args[0][1]
        reads = (full.start_byte >= a0.start_byte and full.end_byte <= a0.end_byte) or \
            any(re.search(rf"\b{re.escape(x)}\b", _t(a0)) for x in names)
        if not reads:
            continue
        if _is_json_call(c):
            out.append(c)
            continue
        if re.search(r"(?i)json|parse|extract|decode", c.name):
            ev = Ev(m, fn, c.node.start_byte)
            tgt = ev.target(c)
            if tgt is not None and re.search(r"readValue|readTree|fromJson|decodeFromString|JSONObject|parseObject|parseString", _t(tgt[1])):
                out.append(c)
    return out


def _consequence(c: Call) -> str:
    """What a failed parse does: `fails` (no handler, or one that rethrows), `default` (a handler that goes on)."""
    n = c.node
    for a in _ancestors(n):
        if a.type in FN_TYPES and a.type not in ("lambda_literal", "lambda_expression"):
            return "fails"
        if a.type in ("lambda_literal",) and a.parent is not None and a.parent.type == "annotated_lambda":
            call = a.parent.parent
            cc = _call(call) if call is not None else None
            if cc is not None and cc.name == "runCatching":
                after = _t(call.parent) if call.parent is not None else ""
                return "fails" if re.search(r"getOrThrow|onFailure\s*\{[^}]*throw", after) else "default" if re.search(
                    r"getOrNull|getOrDefault|getOrElse", after) else "fails"
        if a.type in ("try_statement", "try_with_resources_statement", "try_expression"):
            body = a.child_by_field_name("body") or next((x for x in a.named_children if x.type == "block"), None)
            if body is None or not (body.start_byte <= n.start_byte < body.end_byte):
                continue
            catches = [x for x in a.named_children if x.type in ("catch_clause", "catch_block")]
            if not catches:
                continue
            if all(re.search(r"\bthrow\b", _t(x)) for x in catches):
                return "fails"
            return "default"
    return "fails"


def _lift(fn, full):
    """A request that is the last expression of a lambda (`withContext(IO) { model.generate(r) }`, `runCatching { ... }`,
    `() -> client.call(..)`): the lambda's value is the value of the call it is handed to; read that call instead."""
    for _ in range(4):
        if fn is None or fn.type not in ("lambda_literal", "lambda_expression"):
            break
        p = full.parent
        if fn.type == "lambda_literal":
            ok = p is not None and (p == fn or p.type == "statements" and p.parent == fn) and full.next_named_sibling is None
        else:
            ok = p == fn
        if not ok:
            break
        call = fn.parent
        while call is not None and call.type in ("annotated_lambda", "call_suffix", "value_argument", "value_arguments", "argument_list"):
            call = call.parent
        if call is None or call.type not in CALL_TYPES:
            break
        full, _ = _full(call)
        fn = _fn_of(full)
    return fn, full


def _usage(m: Mod, fn, node, direct_text: bool = False, how: str = "") -> dict:
    full, tail = _full(node)
    if direct_text or not tail:
        fn2, full2 = _lift(fn, full)
        if full2 is not full:
            fn, full, tail = fn2, full2, []
    target = _target_of(full)
    texty = direct_text or any(TEXT_TAIL.match(x) for x in tail[:1]) and bool(tail)
    body_fn = _named(fn) if fn is not None else None
    fn_text = _t(fn) if fn is not None else ""
    end = (fn.end_byte if fn is not None else len(m.b))
    after = m.b[full.end_byte:end].decode("utf-8", "replace")
    names = _text_names(fn, full.end_byte, {target})
    ret_whole, returns_text = False, False
    in_ret = next((a for a in _ancestors(full) if a.type in ("return_statement", "return_expression", "jump_expression") + FN_TYPES), None)
    if in_ret is not None and in_ret.type not in FN_TYPES and _t(in_ret).startswith("return"):
        if texty:
            returns_text = True
        else:
            ret_whole = True
    # Kotlin expression body (`fun f() = client.x(...)`) or the last expression of a lambda / runCatching block
    if fn is not None and full.parent is not None and (full.parent.type == "function_body" or
                                                       full.parent.type in ("statements", "lambda_literal") and full.next_named_sibling is None):
        if texty:
            returns_text = True
        else:
            ret_whole = True
    rets = [r for r in _walk(fn) if r.type in ("return_statement", "jump_expression", "return_expression") and _t(r).startswith("return")
            and r.start_byte > full.end_byte] if fn is not None else []
    last = None
    if fn is not None and fn.type in ("lambda_literal",) or (fn is not None and _body(fn) is not None and _body(fn).type in ("function_body", "block", "statements")):
        b = _body(fn)
        kids = [k for k in (b.named_children if b is not None else []) if "comment" not in k.type]
        while kids and kids[-1].type in ("block", "statements"):
            kids = [k for k in kids[-1].named_children if "comment" not in k.type]
        if fn is not None and fn.type in ("lambda_literal",) or (fn is not None and fn.type == "function_declaration" and not rets):
            last = kids[-1] if kids else None
    for r in rets + ([last] if last is not None and last.start_byte > full.end_byte else []):
        rt = _t(r)
        if target and re.search(rf"^(return\s+)?(this\.)?{re.escape(target)}\s*;?$", rt.strip()):
            if target in names and (texty or direct_text):
                returns_text = True
            else:
                ret_whole = True
        elif FINISH.search(rt):
            ret_whole = True
        elif any(re.search(rf"\b{re.escape(x)}\b", rt) for x in names - {target}) or (texty and target and re.search(rf"\b{re.escape(target)}\b", rt)):
            returns_text = True
        elif target and re.search(rf"\b{re.escape(target)}\b", rt) and TEXT_USE.search(rt):
            returns_text = True
    text_used = texty or bool(TEXT_USE.search(after)) and bool(target) or any(re.search(rf"\b{re.escape(x)}\b", after) for x in names - {target}) \
        or (bool(target) and texty)
    if direct_text:       # the value is the reply's text (or a result holding it): used when read, handed on or returned
        text_used = any(TEXT_USE.search(x) or re.search(rf"(^|[(,=+]|return)\s*{re.escape(target)}\s*([,)+;]|$)", x.strip())
                        or re.search(rf"\$\{{?{re.escape(target)}\b", x) for x in after.splitlines() if re.search(rf"\b{re.escape(target)}\b", x)) \
            if target else full.parent is not None and full.parent.type in ("argument_list", "value_argument", "binary_expression",
                                                                            "return_statement", "jump_expression", "variable_declarator",
                                                                            "interpolation", "function_body", "string_literal",
                                                                            "return_expression")
        text_used = text_used or bool(TEXT_USE.search(m.b[node.end_byte:full.end_byte].decode("utf-8", "replace")))     # `.onSuccess { r -> r.text }`
        text_used = text_used or any(re.search(rf"\b{re.escape(x)}\b", after) for x in names - {target})
    parses = _parses(m, fn, full.end_byte, names | ({target} if target else set()), texty, full)
    if how == "http" and target:
        # a raw request's body read whole (`JSON.readTree(body)`, a repository `parseResponse(body)`) is the API's
        # envelope: a reply cut at the limit still parses there; the cut shows in the text read out of it
        parses = [p for p in parses if not (p.args and _t(_strip(p.args[0][1])) == target)]
    cut = ""
    for p in parses:
        cq = _consequence(p)
        cut = "fails" if cq == "fails" or cut == "fails" else cq
    js = None
    for p in parses:
        lo = fn.start_byte if fn is not None else 0
        before = m.b[lo:p.node.start_byte].decode("utf-8", "replace")
        if direct_text and full.end_byte <= p.node.start_byte:     # the value is the reply's text: not a whole response handed on
            before = m.b[lo:full.start_byte].decode("utf-8", "replace") + "reply_text" + m.b[full.end_byte:p.node.start_byte].decode("utf-8", "replace")
        callee = (_t(p.recv) + "." if p.recv is not None else "") + p.name
        js = J.info(m.rel, p.node.start_point[0] + 1, _t(p.args[0][1]), before, how, callee)
        if js is not None:
            break
    if "entity" == (tail[0] if tail else "") or "responseEntity" in tail[:1]:
        cut = cut or "parse"
    return {"finish_checked": _finish_checked(_t(body_fn) if body_fn is not None else fn_text), "text_used": bool(text_used),
            "parsed": bool(parses), "returns_reply": ret_whole and not returns_text, "returns_text": returns_text and not cut,
            "reply_name": target, "on_cut": cut, "json": js}


# --- sites ------------------------------------------------------------------------------------------------------------

def _site(m: Mod, fn, node, req: dict, how: str, ev: Ev, usage: dict, via: dict | None = None) -> dict:
    line = node.start_point[0] + 1
    lines = m.src.splitlines()
    code = (lines[line - 1] if line - 1 < len(lines) else "").strip()[:200]
    api = req["api"]
    provider = "anthropic" if api == "anthropic" or "claude" in (req.get("model") or "") else "google" if api == "gemini" else "openai-compatible"
    return {"file": m.rel, "line": line, "end_line": node.end_point[0] + 1, "language": m.lang, "runtime": "jvm", "symbol": _symbol(fn),
            "function": _fn_name(_named(fn)), "text": f"{code}|{via.get('file') if via else ''}", "code": code, "api": api, "provider": provider,
            "how": how, "model": req["model"], "cap": req["cap"], "cap_key": req["cap_key"], "cap_given": req["cap_given"],
            "structured": req["structured"], "stream": req["stream"], "thinking": req["thinking"], "thinking_off": req.get("thinking_off", False),
            "cache_control": req["cache_control"], "usage": usage, "parts": P.describe(req["msgs"]), "_msgs": req["msgs"], "_schema": req.get("schema"),
            "params_used": sorted(ev.used), **({"via": {k: v for k, v in via.items() if k != "usage"}} if via else {}),
            # an embeddings request has no text reply: set aside from the reply rules, read by the loop and timeout rules
            **({"output": "media", "embedding": True} if api == "embeddings" else {})}


def _send_node(fn, c: Call, how: str):
    """An HTTP request built here is sent where `newCall(req).execute()` / `client.send(req, ..)` / `.retrieve()` is."""
    if how != "http":
        return c.node
    full, _ = _full(c.node)
    target = _target_of(full)
    if not target or fn is None:
        return full if full is not c.node else c.node
    for cc in _calls(_body(_named(fn)) or fn):
        if cc.node.start_byte > full.end_byte and cc.name in ("newCall", "send", "sendAsync", "execute", "exchange") and cc.args and \
                _t(cc.args[0][1]) == target:
            return cc.node
    return c.node


def _direct_text(api: str, c: Call, ev: Ev) -> bool:
    """The call's value is the reply's text itself (LangChain4j `chat(String)`, Spring AI `.content()` is a tail)."""
    if api == "lc4j" and len(c.args) == 1 and _str_like(ev, c.args[0][1]):
        return True
    return False


class _W:
    def __init__(self, m, fn, c, got, send, site, nxt, direct, fields_only=False):
        self.m, self.fn, self.c, self.got, self.send, self.site, self.next, self.direct = m, fn, c, got, send, site, nxt, direct
        self.fields_only = fields_only


def _follow(ev: Ev) -> bool:
    top = _named(ev.fn)
    own = {n for n, _ in _params(top)} if top is not None else set()
    return bool(ev.used & own) or bool(ev.fields_used)


def _ctor_of(cev: Ev, recv):
    """The constructor call a receiver is (`new Cls(a, b).run()`, `Cls(a, b).run()`, or a local set to one): Call or None."""
    r = _strip(recv) if recv is not None else None
    for _ in range(2):
        if r is None:
            return None
        if r.type in ("identifier", "simple_identifier"):
            got = cev.lookup(_t(r))
            if got is None or got[0] == "param" or got[0] is not cev:
                return None
            r = _strip(got[1])
            continue
        c = _call(r) if r.type in CALL_TYPES else None
        return c if c is not None and (c.new or c.recv is None and c.name[:1].isupper()) else None
    return None


def _field_bind(cev: Ev, recv, wtop) -> dict:
    """Fields of the wrapper's class that its constructor sets from its parameters, bound to the caller's constructor
    arguments."""
    c = _ctor_of(cev, recv)
    cls = _class_of(wtop)
    if c is None or cls is None or c.name != _class_name(cls):
        return {}
    out = {}
    for n in _walk(cls):
        if n.type in ("constructor_declaration", "secondary_constructor") and _class_of(n) == cls and _arity_ok(n, c):
            args = _bind_args(cev, c, n)
            for f, ws in Ev(cev.m, n, n.end_byte).m.writes(n).items():
                for w in ws:
                    v = _t(_strip(w[1]))
                    if v in args:
                        out[f] = args[v]
            break
        if n.type == "primary_constructor" and c.args:      # Kotlin `class A(private val builder: B)`
            names = [_t(x) for p in _walk(n) if p.type == "class_parameter" for x in p.named_children[:3] if x.type == "identifier"][:len(c.args)]
            for i, (an, av) in enumerate(c.args):
                k = an or (names[i] if i < len(names) else None)
                if k:
                    out[k] = (cev, av)
            break
    return out


def java_sites(root: Path, files: list[str], max_callers: int = 50) -> list[dict]:
    files = [f for f in files if f.endswith((".java", ".kt", ".kts")) and not re.search(r"(^|/)(src/test|src/androidTest|test|tests|testFixtures)/|Tests?\.(java|kt)$|"
                                                                                       r"(^|/)(build|target|generated)/", f)]
    repo = Repo(root, files)
    if not any(TRIGGER.search(src) for src in repo.texts.values()):
        return []
    out, wrappers, seeds = [], [], []
    spring_repo = _spring_repo(repo)
    for rel in files:
        src = repo.texts.get(rel) or ""
        if not src or not (TRIGGER.search(src) or spring_repo and STORE_USE.search(src)):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for c in list(_calls(m.tree.root_node)):
            try:
                fn = _fn_of(c.node)
                ev = Ev(m, fn, c.node.start_byte)
                got = _api(m, ev, c)
                if not got:
                    continue
                req = _request(ev, c, got)
                how = got[1]
                send = _send_node(fn, c, how)
                use = _usage(m, fn, send if how == "http" else c.node, _direct_text(got[0], c, ev), how)
                if req.get("sdk_parse"):       # the SDK parses the reply into the class it was handed: a cut reply fails there
                    use["on_cut"] = use.get("on_cut") or "parse"
                if got[0] == "spring" and (use.get("on_cut") == "parse" or _spring_entity(c.node)):
                    req["structured"] = sorted(set(req["structured"]) | {"entity"})
                # the repository's own embedding model or store delegating (`embed(text)` calling `primary.embed(text)`): calls
                # through the library's interface cannot be told from calls to it, so its callers are not followed
                own_impl = req["api"] == "embeddings" and how == "sdk" and _fn_name(_named(fn)) in EMBED_CALLS + STORE_CALLS and \
                    _implements(fn, r"\b\w*(?:EmbeddingModel|VectorStore)\b")
                site = _site(m, fn, send, req, how, ev, use)
                out.append(site)
                seeds.append((m, fn, site))
                # an embedding model or store of the repository's own that delegates (`embed(text)` calling `primary.embed(text)`):
                # calls through the library's interface cannot be told from calls to it, so its callers are not followed
                if fn is not None and _fn_name(_named(fn)) and _follow(ev) and not own_impl:
                    own = {n for n, _ in _params(_named(fn))}
                    wrappers.append(_W(m, fn, c, got, send, site, None, _direct_text(got[0], c, ev), fields_only=not (ev.used & own)))
            except RecursionError:
                continue
    out += _ai_service_sites(repo, files, max_callers, wrappers)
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

def _far(repo: Repo, files: list[str], seeds: list) -> None:
    """Parses of a reply's text in functions that get it back through any number of calls (replyflow.follow), put on the
    request sites they read as `far_json` (as go_extract._far). A call is tied to a method as the hops tie it (_tied:
    receiver type, interface or base class, constructor, static import); a function hands the reply back when _usage at
    the call says it returns the reply or its text, and the parse is _usage's, read at the call."""
    fns, sd, text = {}, {}, {}
    for i, (m, fn, site) in enumerate(seeds):
        u = site.get("usage") or {}
        top = _named(fn)
        if top is None or not _fn_name(top) or _fn_name(top) == "<init>" or not (u.get("returns_reply") or u.get("returns_text")):
            continue
        k = (m.rel, top.start_byte)
        fns[k] = (m, top)
        sd.setdefault(k, set()).add(i)
        text[k] = text.get(k, False) or bool(u.get("returns_text"))
    if not sd:
        return
    calls_of: dict = {}
    nodes: dict = {}
    memo: dict = {}

    def callers(k):
        m0, f0 = fns[k]
        name = _fn_name(f0)
        w = _W(m0, f0, None, None, None, None, None, False)
        rx = re.compile(rf"\b{re.escape(name)}\s*[({{]")
        out = []
        for rel in (r for r in files if rx.search(repo.texts.get(r) or "")):
            m = repo.mod(rel)
            if m is None:
                continue
            if rel not in calls_of:
                calls_of[rel] = list(_calls(m.tree.root_node))
            for c in calls_of[rel]:
                if c.name != name:
                    continue
                fn = _fn_of(c.node)
                top = _named(fn)
                if top is None or not _fn_name(top) or (m is m0 and top == f0) or not _tied(repo, m, c, w):
                    continue
                ck, cl = (m.rel, top.start_byte), (m.rel, c.node.start_byte)
                fns.setdefault(ck, (m, top))
                nodes[cl] = (m, fn, c, k)
                out.append((ck, cl))
        return out

    def use(k, cl):
        if (k, cl) not in memo:
            m, fn, c, callee = nodes[cl]
            try:
                u = _usage(m, fn, c.node, direct_text=text.get(callee, False))
            except RecursionError:
                u = {}
            lifted, _ = _lift(fn, _full(c.node)[0])
            if _named(lifted) is not lifted:      # the value is a lambda's: what the function returns is not known
                u = {**u, "returns_reply": False, "returns_text": False}
            memo[(k, cl)] = u
            if u.get("returns_text"):
                text[k] = True
        return memo[(k, cl)]

    def returns(k, cl):
        u = use(k, cl)
        return bool(u.get("returns_reply") or u.get("returns_text"))

    def parses(k, cl):
        u = use(k, cl)
        js = u.get("json")
        if not js:
            return []
        m, fn, c, _ = nodes[cl]
        top = _named(fn)
        return [{**js, "function": _fn_name(top), "symbol": _symbol(top), "on_bad": u.get("on_cut") or "fails",
                 "src": {"file": m.rel, "line": c.node.start_point[0] + 1}}]

    for p in RF.follow(sd, callers, returns, parses):
        for i in p.pop("requests"):
            site = seeds[i][2]
            js = (site.get("usage") or {}).get("json") or {}
            if (js.get("file"), js.get("line")) != (p["file"], p["line"]):
                site.setdefault("far_json", []).append(p)


def _spring_entity(node) -> bool:
    _, tail = _full(node)
    return bool(tail) and tail[0] in ("entity", "responseEntity")


def _through(cev: Ev, c: Call, w: _W):
    top = _named(w.fn)
    bind = {**_field_bind(cev, c.recv, top), **_bind_args(cev, c, top)}
    if (c.recv is None or _t(c.recv) == "this") and cev.named is not None and _class_of(cev.named) == _class_of(top):
        # a method of the same object: the fields a caller's constructor call bound stay bound (`execute()` -> `runRound()`)
        mine = {n for n, _ in _params(cev.named)}
        bind = {**{k: v for k, v in cev.bind.items() if k not in mine}, **bind}
    ev = Ev(w.m, w.fn, w.c.node.start_byte, bind, cev.steps, 0)
    if w.next is not None:
        if not _same_impl(ev, w.c, w.next):
            return None, w
        return _through(ev, w.c, w.next)
    got = w.got
    if got[0] == "ai":
        return _ai_request(ev, w.c, *got[2]), w
    if got[1] == "http" or isinstance(got[2], Req):
        g2 = _api(w.m, ev, w.c)
        if not g2:
            return None, w
        return _request(ev, w.c, g2), w
    return _request(ev, w.c, got), w


def _same_impl(ev: Ev, c: Call, nxt: _W) -> bool:
    """False when the call's receiver is bound to an object of a repository class (`run(ClaudeImpl(o))` handing `llm` on)
    that is not the class of the next wrapper, nor one it extends."""
    r = c.recv
    if r is None or r.type not in ("identifier", "simple_identifier") or _t(r) not in ev.bind:
        return True
    bev, bv = ev.bind[_t(r)]
    bc = _call(_strip(bv)) if _strip(bv) is not None and _strip(bv).type in CALL_TYPES else None
    if bc is None or not (bc.new or bc.recv is None and bc.name[:1].isupper()) or bc.name not in ev.m.repo.classes:
        return True
    wcls = _class_of(_named(nxt.fn))
    name = _class_name(wcls)
    if bc.name == name:
        return True
    for mm, cn in ev.m.repo.class_nodes(bc.name):
        if name in ev.m.repo.supers(mm, cn):
            return True
    return False


def _recv_type(m: Mod, fn, recv, depth: int = 0) -> str:
    """The declared type name of a call's receiver (a local, a parameter, a field; a name set from another name or from a
    function of the repository whose return type is declared), or ''."""
    if recv is None or depth > 3:
        return ""
    name = _t(recv).replace("this.", "").replace("?", "")
    rc = _call(recv) if recv.type in CALL_TYPES else None
    if rc is not None and rc.recv is None and not rc.args and not rc.new:     # `agent().answer(..)`: the accessor's return type
        r = re.search(rf"\bfun\s+{re.escape(rc.name)}\s*\(\s*\)\s*:\s*([\w.]+)|\b([A-Z][\w.]*)(?:<[^>]*>)?\s+{re.escape(rc.name)}\s*\(\s*\)", m.src)
        return _type_name(r.group(1) or r.group(2)) if r else ""
    if not re.match(r"^\w+$", name):
        return ""
    ev = Ev(m, fn, recv.start_byte)
    d = _declared(ev, name)
    if not d:
        return ""
    ai = re.search(r"\bAiServices\s*\.\s*(?:builder|create)\s*\(\s*([A-Z]\w*)\s*(?:\.class|::class)", d)
    if ai:      # `var a = AiServices.builder(Coach.class)...build()`
        return ai.group(1)
    mm = re.search(r"(?:val|var)\s+\w+\s*:\s*([\w.]+)", d) or re.match(r"^\s*(?:(?:private|public|protected|final|static|transient|volatile)\s+)*([A-Z][\w.]*)", d) \
        or re.search(r"=\s*(?:new\s+)?([A-Z]\w*)\s*[(<{]", d) or re.search(r"^([A-Z]\w*)$", d.strip())
    if mm:
        return _type_name(mm.group(1))
    mm = re.search(r"=\s*(?:this\.)?([a-z]\w*)\s*(\(|\?:|$|\.\w+\(|!!)", d)
    if mm and mm.group(2) != "(" and mm.group(1) != name:      # `val x = llm ?: return`: the type of `llm`
        for nd in _walk(_named(fn) or fn or m.tree.root_node):
            if nd.type in ("identifier", "simple_identifier") and _t(nd) == mm.group(1) and nd.start_byte < recv.start_byte:
                return _recv_type(m, fn, nd, depth + 1)
        return ""
    if mm and mm.group(2) == "(":     # `val x = make()`: the declared return type of `make`
        r = re.search(rf"\bfun\s+(?:<[^>]*>\s*)?{re.escape(mm.group(1))}\s*\([^)]*\)\s*:\s*([\w.]+)|\b([A-Z][\w.]*)(?:<[^>]*>)?\s+{re.escape(mm.group(1))}\s*\(", m.src)
        if r:
            return _type_name(r.group(1) or r.group(2))
    return ""


def _tied(repo: Repo, m: Mod, c: Call, w: _W) -> bool:
    wtop = _named(w.fn)
    wname = _fn_name(wtop)
    if c.name != wname or not _arity_ok(wtop, c):
        return False
    wcls = _class_of(wtop)
    wcname = _class_name(wcls)
    r = _t(c.recv) if c.recv is not None else ""
    fn = _fn_of(c.node)
    if r == "" and wcls is not None and re.search(rf"(?m)^\s*import\s+static\s+[\w.]*\b{re.escape(wcname)}\.({re.escape(wname)}|\*)\s*;", m.src):
        return True
    if r in ("", "this"):
        ccls = _class_of(c.node)
        if wcls is None:
            return m.rel == w.m.rel or repo.fn_count.get(wname, 0) == 1
        return ccls is not None and (_class_name(ccls) == wcname or wcname in repo.supers(m, ccls) or
                                     _class_name(ccls) in repo.supers(w.m, wcls) or (ccls.type == "companion_object" and _class_of(ccls) == wcls))
    ctor = _ctor_of(Ev(m, fn, c.node.start_byte), c.recv) if c.recv is not None else None
    if w.fields_only and ctor is None:
        return False        # the request reads only what the constructor set: only a caller that builds the object adds to it
    if ctor is not None:
        return ctor.name == wcname or wcname in {s for mm, cn in repo.class_nodes(ctor.name) for s in repo.supers(mm, cn)}
    if r[:1].isupper() and re.match(r"^[\w.]+$", r):
        return r.split(".")[-1] == wcname or r.split(".")[-1] == "Companion" and r.split(".")[0] == wcname
    ty = _recv_type(m, fn, c.recv)
    if ty:
        return ty == wcname or ty in repo.supers(w.m, wcls)
    return repo.fn_count.get(wname, 0) == 1


def _callers(repo: Repo, files: list[str], wrappers: list, max_callers: int, relays: list) -> list[dict]:
    if not wrappers:
        return []
    names = {_fn_name(_named(w.fn)) for w in wrappers}
    rx = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\s*[({]")
    out, count = [], {}
    for rel in files:
        src = repo.texts.get(rel) or ""
        if not rx.search(src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for c in list(_calls(m.tree.root_node)):
            if c.name not in names:
                continue
            fn = _fn_of(c.node)
            for w in wrappers:
                key = (w.m.rel, w.fn.start_byte)
                wtop = _named(w.fn)
                if count.get(key, 0) >= max_callers or (fn is not None and _named(fn) == wtop):
                    continue
                if not _tied(repo, m, c, w):
                    continue
                cev = Ev(m, fn, c.node.start_byte)
                try:
                    req, sender = _through(cev, c, w)
                except RecursionError:
                    continue
                if req is None:
                    continue
                wu = w.site.get("usage") or {}
                if wu.get("returns_reply") or wu.get("returns_text") or not wu.get("text_used"):
                    use = P.from_wrapper(_usage(m, fn, c.node, direct_text=bool(wu.get("returns_text"))), wu)
                else:
                    use = wu
                if use.get("on_cut") == "fails" and wu.get("on_cut") == "fails" and _consequence(c) == "default":
                    use = {**use, "on_cut": "default"}      # the wrapper's parse throws; this caller catches it and goes on
                via = {"file": sender.m.rel, "line": sender.send.start_point[0] + 1, "function": _fn_name(_named(sender.fn)), "usage": use}
                site = _site(m, fn, c.node, req, sender.got[1], cev, use, via=via)
                site.update(file=m.rel, symbol=_symbol(fn), function=_fn_name(_named(fn)))
                out.append(site)
                count[key] = count.get(key, 0) + 1
                # a method of the same object reading the constructor's fields (`execute()` -> `runRound()`): its callers
                # are the ones that build the object, so the walk goes on as a fields-only wrapper
                same_obj = w.fields_only and (c.recv is None or _t(c.recv) == "this") and fn is not None and _class_of(_named(fn)) == _class_of(wtop)
                if fn is not None and _fn_name(_named(fn)) and (_follow(cev) or same_obj):
                    own = {n for n, _ in _params(_named(fn))}
                    relays.append(_W(m, fn, c, w.got, c.node, {"usage": use, "params_used": sorted(cev.used)}, w, False,
                                     fields_only=not (cev.used & own)))
    return out


# --- LangChain4j AiServices -------------------------------------------------------------------------------------------

def _ai_service_sites(repo: Repo, files: list[str], max_callers: int, wrappers: list) -> list[dict]:
    """A call of a method of an interface built by AiServices sends a request: the system prompt from `@SystemMessage`, the
    user message from `@UserMessage` or the argument, the model from the builder's `.chatModel(..)`; a method that returns a
    type other than text is parsed into that type by the library (structured)."""
    svc = repo.ai_services()
    if not svc:
        return []
    out = []
    methods: dict = {}      # method name -> [(interface name, Mod, fn)]
    for name in svc:
        for m, node in repo.class_nodes(name):
            if node.type != "interface_declaration":
                continue
            for f in _walk(node):
                if f.type in ("method_declaration", "function_declaration") and _class_of(f) == node:
                    methods.setdefault(_fn_name(f), []).append((name, m, f))
    rx = re.compile(r"\b(" + "|".join(re.escape(n) for n in methods) + r")\s*\(") if methods else None
    count: dict = {}
    for rel in files:
        src = repo.texts.get(rel) or ""
        if rx is None or not rx.search(src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for c in list(_calls(m.tree.root_node)):
            if c.name not in methods or c.recv is None:
                continue
            fn = _fn_of(c.node)
            ty = _recv_type(m, fn, c.recv)
            hits = [h for h in methods[c.name] if h[0] == ty]
            hits = [h for h in hits if h[1] is m] or [h for h in hits if _imports(m, h[1])] or hits
            if not hits:
                continue
            iname, im, f = hits[0]
            if count.get((iname, im.rel, c.name), 0) >= max_callers:
                continue
            rname = _t(c.recv).replace("this.", "")
            bs = [b for b in svc.get(iname) or [] if b[0] is im or b[0] is m]
            bs = [b for b in bs if _target_of(b[1]) == rname] or bs
            ev = Ev(m, fn, c.node.start_byte)
            req = _ai_request(ev, c, im, f, bs)
            use = _usage(m, fn, c.node, direct_text=not req["structured"])
            if req["structured"]:
                use["on_cut"] = use.get("on_cut") or "parse"
            site = _site(m, fn, c.node, req, "sdk", ev, use)
            out.append(site)
            if fn is not None and _fn_name(_named(fn)) and _follow(ev):
                own = {n for n, _ in _params(_named(fn))}
                wrappers.append(_W(m, fn, c, ("ai", "sdk", (im, f, bs), None), c.node, site, None, not req["structured"],
                                   fields_only=not (ev.used & own)))
            count[(iname, im.rel, c.name)] = count.get((iname, im.rel, c.name), 0) + 1
    return out


def _imports(m: Mod, other: Mod) -> bool:
    pkg = re.search(r"(?m)^\s*package\s+([\w.]+)", other.src)
    return bool(pkg) and pkg.group(1) in m.src


def _ai_request(ev: Ev, c: Call, im: Mod, f, builders: list) -> dict:
    msgs: list[P.Message] = []
    req = Req()
    head = _t(f)
    for ann, role in (("SystemMessage", "system"), ("UserMessage", "user")):
        mm = re.search(rf"@{ann}\s*\(", head)
        if mm:
            a = next((x for x in _walk(f) if x.type in ("annotation", "annotated_lambda", "multiline_string_literal", "string_literal")
                      and x.start_byte > f.start_byte + mm.end() - 1), None)
            av = next((x for x in _walk(f) if x.start_byte >= f.start_byte + mm.end() and (x.type in ("string_literal", "multiline_string_literal")
                                                                                         or x.type == "text_block")), None)
            if av is not None:
                aev = Ev(im, None, av.start_byte)
                msgs.append(P.Message(role, aev.text(av)))
    for _, a in c.args:
        msgs.append(P.Message("user", ev.text(a)))
    ret = _t(f.child_by_field_name("type")) if f.type == "method_declaration" else (_t(next((x for x in f.children if x.type.endswith("_type")
                                                                                         and x.prev_sibling is not None and _t(x.prev_sibling) == ":"), None)))
    structured = [] if re.match(r"^\s*(String|TokenStream|Flux<String>|void|Unit|Result<String>|AiMessage|Response<AiMessage>|)\s*$", ret or "") else ["entity"]
    model, api = "", "openai_chat"
    for bm, b in builders[:1]:
        bev = Ev(bm, _fn_of(b), b.end_byte)
        for cc in _chain_calls(b):
            if cc.name in ("chatModel", "chatLanguageModel", "streamingChatModel", "streamingChatLanguageModel") and cc.args:
                _read_obj(bev, cc.args[0][1], req)
                api = _provider_of_type(_t(cc.args[0][1]) + " " + _declared(bev, _t(cc.args[0][1]).replace("this.", "")))
            elif cc.name in ("tools",) and cc.args:
                req.put("tools", bev, cc.args[0][1])
            elif cc.name == "systemMessageProvider":
                msgs.insert(0, P.Message("system", P.var(_t(cc.node)[:80])))
        if "model" in req.fields:
            mp = req.fields["model"][0].text(req.fields["model"][1], model=True)
            model = P.text_of(mp) if mp and P.static(mp) else ""
    fl = req.fields
    cap_key = next((k for k in CAP_KEYS if k in fl), "")
    cap = fl[cap_key][0].int_of(fl[cap_key][1]) if cap_key else None
    tk = [k for k in THINK_KEYS if k in fl]
    thinking = [k for k in tk if not THINK_OFF.search(_t(fl[k][1]))]
    if "tools" in fl:
        msgs.insert(0, P.Message("tools", P.same(_t(fl["tools"][1])[:80])))
    return {"msgs": _order(msgs), "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key),
            "structured": structured + [k for k in STRUCT_KEYS if k in fl and k not in ("tools",)],
            "stream": bool(re.search(r"TokenStream|Flux|Stream<", ret or "")), "thinking": thinking,
            "thinking_off": bool(tk) and not thinking, "schema": None, "cache_control": req.cache, "api": api}
