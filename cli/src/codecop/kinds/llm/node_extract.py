"""Discovery of the llm kind for TypeScript and JavaScript (tree-sitter; nothing is imported or run). The same sites as
the Python reader (extract.py):

  sdk       `<client>.chat.completions.create|parse|stream(...)`, `<client>.responses.create|parse|stream(...)`,
            `<client>.messages.create|stream(...)` (Anthropic), `<client>.models.generateContent(...)` and a model's
            `.generateContent(...)` (Google), the AI SDK's `generateText|streamText|generateObject|streamObject({...})`
  http      `fetch(url, {body: JSON.stringify(payload)})` or `axios.post(url, payload)` where the URL reaches a model API's
            path (`/chat/completions`, `/v1/messages`, `:generateContent`, `/api/chat`)
  wrapper   the callers of a function of the repository that sends one of the above with a system prompt or message list
            it is handed (same file, imported by a relative path or from a workspace package; a caller that hands its
            own parameters on is followed up to three hops), and of a
            method whose object is declared as a type (`llm.complete({...})` with `llm: Llm`, where a class implements
            `Llm` or a factory returns one); an object literal argument is read field by field (`req.system`)
  prompt    a system prompt where the code writes it: `system:` / `systemInstruction:` / `instructions:`, a
            `{role: "system", content}` message, a constant named like `SYSTEM_PROMPT`

A request is read into parts (prompt.py): text written in the code, values that change per call, and what is not read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ...discover.base import read_text
from ..regex.extract import _ancestors, _t, _walk, parser, vendored
from . import jsontext as J, prompt as P, replyflow as RF

TRIGGER = re.compile(r"openai|anthropic|@google/gen|generative-ai|groq|mistral|ollama|cohere|deepseek|openrouter|together|['\"]ai['\"]|@ai-sdk|"
                     r"chat/completions|/messages|generateContent|/api/chat|completions\.create|messages\.create|generativelanguage\.googleapis|"
                     r"/responses\b|langchain|[eE]mbed|\.invoke\(|\.bindTools\(|createReactAgent|/converse\b|client-bedrock-runtime")
CHAINS = {("chat", "completions", "create"): "openai_chat", ("chat", "completions", "parse"): "openai_chat",
          ("chat", "completions", "stream"): "openai_chat", ("responses", "create"): "openai_responses", ("responses", "parse"): "openai_responses",
          ("responses", "stream"): "openai_responses", ("messages", "create"): "anthropic", ("messages", "stream"): "anthropic",
          ("models", "generateContent"): "gemini", ("models", "generateContentStream"): "gemini",
          ("chat", "complete"): "openai_chat", ("chat", "stream"): "openai_chat"}     # @mistralai/mistralai
# OpenAI Assistants: the methods that start a run on a thread, or hand a run its tool outputs (each makes the model answer)
RUNS = {"create", "stream", "createAndPoll", "createAndStream", "submitToolOutputs", "submitToolOutputsStream", "submitToolOutputsAndPoll"}
# The Claude Agent SDK's `query({prompt, options})`: options give the model, `systemPrompt` (or the CLI's preset with text
# appended), thinking (`thinking`, `maxThinkingTokens`, `effort`), `outputFormat`, and the output limit through the CLI's
# environment (`env: {CLAUDE_CODE_MAX_OUTPUT_TOKENS}`). The CLI caches its prompts by itself.
AGENT_SDK = ("@anthropic-ai/claude-agent-sdk", "@anthropic-ai/claude-code")
AGENT_CAP = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
AI_SDK = {"generateText": "ai_sdk", "streamText": "ai_sdk", "generateObject": "ai_sdk", "streamObject": "ai_sdk"}
# A model API's path where the URL ends (a query string may follow): `/api/chat/sessions` is an app's own route, not Ollama's.
ENDPOINTS = ((re.compile(r"/chat/completions(?![\w/-])"), "openai_chat"), (re.compile(r"/v1/messages(?![\w/-])"), "anthropic"),
             (re.compile(r":(stream)?[gG]enerateContent\b"), "gemini"), (re.compile(r"/api/(?:chat|generate)(?![\w/-])"), "openai_chat"),
             (re.compile(r"/v1/responses(?![\w/-])"), "openai_responses"),
             (re.compile(r"generativelanguage\.googleapis\.com/v\w+/interactions(?![/\w])"), "gemini"),
             (re.compile(r"/model/[^\s/]+/converse(?:-stream)?(?![\w/-])"), "openai_chat"))      # Bedrock Converse over HTTP
# An embeddings API's path (OpenAI-compatible, Ollama, Gemini), where the URL ends.
EMBED_URL = re.compile(r"/embeddings(?![\w/-])|/api/embed(?:dings)?(?![\w/-])|:(?:batchEmbedContents|embedContent)\b")
# The AWS SDK v3 Bedrock Runtime: `client.send(new ConverseCommand({modelId, messages, system, inferenceConfig}))`.
BEDROCK_PKG = "@aws-sdk/client-bedrock-runtime"
BEDROCK_CMDS = {"ConverseCommand": False, "ConverseStreamCommand": True, "InvokeModelCommand": False,
                "InvokeModelWithResponseStreamCommand": True}
# LangChain.js: a chat model class of a langchain package (`new ChatOpenAI({...})`, imported or `await import(..)`ed), run
# with `.invoke/.stream/.batch(messages)`, also from a factory function of the repository that returns one, or through
# a prebuilt agent made with it (`createReactAgent({llm: model})` then `agent.invoke/stream/streamEvents`).
LC_PKG = re.compile(r"^(?:@langchain/|langchain/)")
LC_RUN = ("invoke", "stream", "batch", "streamEvents")
LC_MSG = {"SystemMessage": "system", "HumanMessage": "user", "AIMessage": "assistant", "ToolMessage": "tool", "ChatMessage": "user"}
LC_API = {"ChatAnthropic": "anthropic", "ChatGoogleGenerativeAI": "gemini", "ChatVertexAI": "gemini", "ChatGoogle": "gemini"}
LC_AGENT = re.compile(r"^(?:createReactAgent|createAgent|createToolCallingAgent)$")
# A validation schema's object builder (zod, yup, joi, valibot, io-ts, TypeBox): its fields describe a request, it sends none.
SCHEMA_BUILDER = re.compile(r"^(?:z|zod|yup|Joi|joi|v|t|Type|s)\.(?:object|strictObject|looseObject|passthroughObject|Object|type|interface|partial)$|"
                            r"^[\w.]*[sS]chema\.(?:extend|merge|safeExtend)$")
GEMINI_URL_MODEL = re.compile(r"/models/([\w.-]+):(?:stream)?[gG]enerate")
THINK_OFF = re.compile(r"""^(null|undefined|false|0|['"`](none|disabled|off)['"`])$|type['"]?\s*:\s*['"`](disabled|between_tools)['"`]|budget\w*['"]?\s*:\s*0\b|"""
                       r"""^\{\s*['"]?(?:enabled|enable_thinking|thinking)['"]?\s*:\s*false\s*,?\s*\}$""")
CAP_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxTokens", "maxOutputTokens", "num_predict", "CLAUDE_CODE_MAX_OUTPUT_TOKENS")
STRUCT_KEYS = ("response_format", "responseFormat", "responseSchema", "responseJsonSchema", "tools", "tool_choice", "toolChoice", "schema",
               "output", "experimental_output", "text")
NEEDS = {"model", "messages", "input", "contents", "prompt", "system"}
ENV = re.compile(r"^\(?\s*(process\.env|import\.meta\.env|Deno\.env\.get|Bun\.env)\b[\w.\[\]'\"()?]*\s*\)?$")
CLOCK = re.compile(r"^(new Date|Date\.now|crypto\.randomUUID|randomUUID|Math\.random|performance\.now|uuid|nanoid|v4)\b")
FINISH = re.compile(r"finish_reason|stop_reason|finishReason|stopReason|incomplete_details|status\s*===?\s*['\"]incomplete|truncat")
TEXT_USE = re.compile(r"\.choices\s*\[|\.content\b|\.text\b|output_text|candidates|\.object\b|\.message\b")
PARSE = re.compile(r"JSON\.parse|\.parse\(|jsonrepair|parseJSON")
SYSTEM_KEY = re.compile(r"^['\"]?(system|systemPrompt|system_prompt|systemInstruction|system_instruction|instructions)['\"]?$")
SYSTEM_NAME = re.compile(r"(?i)^_*(system_?(prompt|message|instruction)s?|instructions)$")
# Keys of an object that is (part of) a model request: a short `system:` text beside none of them is a label, not a prompt.
REQUEST_KEYS = {"model", "messages", "prompt", "input", "contents", "tools", "temperature", "max_tokens", "maxTokens", "maxOutputTokens",
                "max_output_tokens", "max_completion_tokens", "generationConfig", "providerOptions", "thinking", "reasoning", "output",
                "schema", "response_format", "responseFormat", "name"}
LABEL_CHARS = 80
FEW_VALUES, FEW_CHARS = 12, 400     # a constant table of at most 12 texts of at most 400 characters picked by a key: one of a few fixed values
FN_TYPES = ("function_declaration", "method_definition", "function_expression", "arrow_function", "function", "generator_function_declaration")
MAX_DEPTH = 5
_DEFAULTS = [False]     # reading a model: the code's default stands for a configured one (a parameter's default or declared type)


def _fn_of(n):
    return next((a for a in _ancestors(n) if a.type in FN_TYPES), None)


def _fn_name(fn) -> str:
    if fn is None:
        return ""
    nm = fn.child_by_field_name("name")
    if nm is not None:
        return _t(nm)
    p = fn.parent
    if p is not None and p.type == "variable_declarator":
        return _t(p.child_by_field_name("name"))
    if p is not None and p.type == "pair":
        return _t(p.child_by_field_name("key")).strip("'\"")
    return ""


def _symbol(fn) -> str:
    if fn is None:
        return "<module>"
    cls = next((a for a in _ancestors(fn) if a.type in ("class_declaration", "class")), None)
    name = _fn_name(fn) or "<anonymous>"
    if cls is not None and cls.child_by_field_name("name") is not None:
        return f"{_t(cls.child_by_field_name('name'))}.{name}"
    return name


def _params(fn) -> set[str]:
    if fn is None:
        return set()
    ps = fn.child_by_field_name("parameters") or fn.child_by_field_name("parameter")
    if ps is None:
        return set()
    return {_t(x) for x in _walk(ps) if x.type in ("identifier", "shorthand_property_identifier_pattern")}


def _unwrap(n):
    while n is not None and n.type in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
                                       "type_assertion"):
        n = n.named_children[0] if n.named_children else None
    return n


class Mod:
    def __init__(self, repo: "Repo", rel: str, src: str):
        self.repo, self.rel, self.src = repo, rel, src
        self.b = src.encode()
        self.tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(self.b)
        self.consts: dict[str, object] = {}
        self.funcs: dict[str, object] = {}
        self.imports: dict[str, tuple[str, str]] = {}
        self.star: list[str] = []
        for n in _walk(self.tree.root_node):
            if n.type == "import_statement":
                srcn = n.child_by_field_name("source")
                mod = _t(srcn).strip("'\"`") if srcn is not None else ""
                for c in _walk(n):
                    if c.type == "import_specifier":
                        nm, al = c.child_by_field_name("name"), c.child_by_field_name("alias")
                        self.imports[_t(al or nm)] = (mod, _t(nm))
                    elif c.type == "import_clause":
                        for x in c.named_children:
                            if x.type == "identifier":
                                self.imports[_t(x)] = (mod, "default")
                    elif c.type == "namespace_import":
                        for x in c.named_children:
                            if x.type == "identifier":
                                self.imports[_t(x)] = (mod, "*")
            elif n.type == "export_statement" and n.child_by_field_name("source") is not None:     # export { X } from "./config"
                mod = _t(n.child_by_field_name("source")).strip("'\"`")
                if not any(c.type == "export_clause" for c in n.named_children):
                    self.star.append(mod)       # export * from "./providers"
                for c in _walk(n):
                    if c.type == "export_specifier":
                        nm, al = c.child_by_field_name("name"), c.child_by_field_name("alias")
                        self.imports.setdefault(_t(al or nm), (mod, _t(nm)))
            elif n.type == "variable_declarator" and _fn_of(n) is None:
                nm, v = n.child_by_field_name("name"), n.child_by_field_name("value")
                if nm is not None and v is not None and nm.type == "identifier":
                    v = _unwrap(v)
                    if v is not None and v.type in ("arrow_function", "function_expression", "function"):
                        self.funcs[_t(nm)] = v
                    elif v is not None:
                        self.consts[_t(nm)] = v
            elif n.type == "function_declaration" and _fn_of(n) is None and n.child_by_field_name("name") is not None:
                self.funcs[_t(n.child_by_field_name("name"))] = n

    def where(self, n) -> str:
        return f"{self.rel}:{n.start_point[0] + 1}"

    def decls(self) -> dict:
        """Types, interfaces and classes declared at the top of the file, by name."""
        if not hasattr(self, "_decls"):
            self._decls = {}
            for n in self.tree.root_node.named_children:
                d = n.named_children[-1] if n.type == "export_statement" and n.named_children else n
                if d.type in DECLS and d.child_by_field_name("name") is not None:
                    self._decls[_t(d.child_by_field_name("name"))] = d
        return self._decls

    def const_of(self, name: str, depth: int = 0):
        """The module and value of a constant this file can see: its own, or one imported (through re-exports)."""
        if name in self.consts:
            return self, self.consts[name]
        got = self.imported(name) if depth < 4 else None
        other = self.repo.mod(got[0]) if got and got[1] not in ("*", "default") else None
        return other.const_of(got[1], depth + 1) if other is not None and other is not self else None

    def imported(self, name: str):
        """(file, name in that file) of an imported name: a relative import, or a package of the repository's workspace;
        a name re-exported with `export * from` is followed to the file that declares it."""
        got = self.imports.get(name)
        if not got:
            return None
        f = self.repo.resolve(self.rel, got[0])
        if not f:
            return None
        if got[1] in ("*", "default"):
            return f, got[1]
        return self.repo.declaring(f, got[1]) or (f, got[1])


DECLS = ("interface_declaration", "type_alias_declaration", "class_declaration", "abstract_class_declaration", "function_declaration",
         "enum_declaration")


class Repo:
    def __init__(self, root: Path, files: list[str]):
        self.root, self.files, self.mods = root, files, {}
        self._set = set(files)

    def mod(self, rel: str):
        if rel not in self.mods:
            src = read_text(self.root / rel)
            try:
                self.mods[rel] = Mod(self, rel, src) if src and not vendored(rel, src) else None
            except Exception:       # noqa: BLE001 -- a file the grammar cannot read is not read
                self.mods[rel] = None
        return self.mods[rel]

    def declaring(self, f: str, name: str, depth: int = 0):
        """(file, name) where a name exported by a file is declared: the file itself, or through `export { X } from` and
        `export * from` (a package's index)."""
        m = self.mod(f) if f else None
        if m is None or depth > 4:
            return None
        if name in m.consts or name in m.funcs or name in m.decls():
            return f, name
        if name in m.imports:
            got = m.imports[name]
            nf = self.resolve(f, got[0])
            return self.declaring(nf, got[1], depth + 1) if nf and got[1] not in ("*", "default") else None
        for spec in m.star:
            got = self.declaring(self.resolve(f, spec), name, depth + 1)
            if got:
                return got
        return None

    def packages(self) -> dict:
        """Workspace packages of the repository (a monorepo's `@scope/name`): package.json `name` -> (directory, the
        entry its `exports["."]`, `module` or `main` names)."""
        if not hasattr(self, "_pkgs"):
            self._pkgs = {}
            seen = set()
            for d in sorted({str(Path(f).parent) for f in self.files}):
                cur = Path(d)
                while str(cur) not in seen:
                    seen.add(str(cur))
                    pj = self.root / cur / "package.json"
                    if pj.is_file():
                        try:
                            meta = json.loads(read_text(pj) or "{}")
                        except ValueError:
                            meta = {}
                        name = meta.get("name") if isinstance(meta, dict) else None
                        if isinstance(name, str) and name and name not in self._pkgs:
                            ex = meta.get("exports")
                            ex = ex.get(".", ex) if isinstance(ex, dict) else ex
                            ex = next((ex.get(k) for k in ("import", "default", "types") if isinstance(ex, dict) and isinstance(ex.get(k), str)), ex)
                            entry = next((e for e in (ex, meta.get("module"), meta.get("main")) if isinstance(e, str)), "")
                            self._pkgs[name] = ("" if str(cur) == "." else str(cur), entry)
                    if cur == cur.parent:
                        break
                    cur = cur.parent
        return self._pkgs

    def _file(self, norm: str) -> str:
        for cand in (norm, *(f"{norm}{e}" for e in (".ts", ".tsx", ".js", ".mjs", ".jsx")),
                     *(f"{norm}/index{e}" for e in (".ts", ".tsx", ".js"))):
            c2 = re.sub(r"\.js$", ".ts", cand) if cand not in self._set else cand
            for c in (cand, c2):
                if c in self._set:
                    return c
        return ""

    def resolve(self, here: str, spec: str) -> str:
        if not spec.startswith((".", "@/", "~/")):
            name = next((n for n in self.packages() if spec == n or spec.startswith(n + "/")), None)
            if name is None:
                return ""
            d, entry = self.packages()[name]
            sub = spec[len(name):].lstrip("/")
            cands = [f"{d}/{sub}", f"{d}/src/{sub}"] if sub else [f"{d}/{entry}", f"{d}/src/index", f"{d}/index"]
            for c in cands:
                got = self._file(str(Path(*_norm(Path(c).parts))) if Path(c).parts else "")
                if got:
                    return got
            return ""
        if spec.startswith(("@/", "~/")):
            bases = [Path(f"src/{spec[2:]}"), Path(spec[2:])]
        else:
            bases = [Path(here).parent / spec]
        for base in bases:
            got = self._file(str(Path(*_norm(base.parts))) if base.parts else "")
            if got:
                return got
        return ""


def _norm(parts) -> list[str]:
    out: list[str] = []
    for p in parts:
        if p == "..":
            if out:
                out.pop()
        elif p != ".":
            out.append(p)
    return out


def _write_index(m: Mod, fn) -> dict:
    """Every write of a name in a function (declarations, assignments, `+=`, push/unshift), by name, in source order:
    built once per function."""
    cache = m.__dict__.setdefault("_writes_by_fn", {})
    key = (fn.start_byte, fn.end_byte)
    if key in cache:
        return cache[key]
    by: dict = {}
    for n in _walk(fn):
        if n.type == "variable_declarator" and n.child_by_field_name("value") is not None and \
                n.child_by_field_name("name").type == "object_pattern":       # `const { system, prompt } = build(...)`
            for k in n.child_by_field_name("name").named_children:
                if k.type == "shorthand_property_identifier_pattern":
                    by.setdefault(_t(k), []).append(("field:" + _t(k), n, n.child_by_field_name("value")))
                elif k.type == "pair_pattern" and k.child_by_field_name("value") is not None and k.child_by_field_name("value").type == "identifier":
                    by.setdefault(_t(k.child_by_field_name("value")), []).append(
                        ("field:" + _t(k.child_by_field_name("key")), n, n.child_by_field_name("value")))
        elif n.type == "variable_declarator" and n.child_by_field_name("value") is not None:
            by.setdefault(_t(n.child_by_field_name("name")), []).append(("set", n, n.child_by_field_name("value")))
        elif n.type == "assignment_expression":
            by.setdefault(_t(n.child_by_field_name("left")), []).append(("set", n, n.child_by_field_name("right")))
        elif n.type == "augmented_assignment_expression" and "+=" in _t(n):
            by.setdefault(_t(n.child_by_field_name("left")), []).append(("add", n, n.child_by_field_name("right")))
        elif n.type == "call_expression":
            f = n.child_by_field_name("function")
            if f is not None and f.type == "member_expression":
                verb = _t(f.child_by_field_name("property"))
                an = n.child_by_field_name("arguments")
                args = an.named_children if an is not None else []
                if verb in ("push", "unshift") and args:
                    for a in args:
                        by.setdefault(_t(f.child_by_field_name("object")), []).append(("append" if verb == "push" else "insert", n, a))
    for v in by.values():
        v.sort(key=lambda x: x[1].start_byte)
    cache[key] = by
    return by


class Render:
    def __init__(self, m: Mod, fn, at: int, bind: dict | None = None, depth: int = 0):
        self.m, self.fn, self.at, self.bind, self.depth = m, fn, at, bind or {}, depth
        self.params = _params(fn)
        self.used: set[str] = set()
        self.bind_msgs: dict = {}      # a message list a caller hands to a parameter, roles kept (`_through`)

    def _writes(self, name: str) -> list:
        if self.fn is None:
            return []
        return [w for w in _write_index(self.m, self.fn).get(name, ()) if w[1].start_byte < self.at]

    def _before(self, st, read, *a):
        """`read(*a)` as of the statement `st` (its writes only): `s = s.trim()` reads the s written before it."""
        keep, self.at = self.at, min(self.at, st.start_byte)
        try:
            return read(*a)
        finally:
            self.at = keep

    def _in_loop(self, n) -> bool:
        for a in _ancestors(n):
            if a == self.fn:
                return False
            if a.type in ("for_statement", "for_in_statement", "while_statement", "do_statement"):
                return True
            if a.type == "arrow_function" and a.parent is not None and a.parent.type == "arguments":
                return True     # .map(x => ...), .forEach(...)
        return False

    def text(self, e) -> list[P.Part]:
        e = _unwrap(e)
        if e is None or self.depth > MAX_DEPTH:
            return P.unk("deep", "")
        w = self.m.where(e)
        t = e.type
        if t == "string":
            return P.lit(_unquote(_t(e)), w)
        if t == "template_string":
            return self._template(e)
        if t in ("number", "true", "false", "null", "undefined"):
            return P.lit(_t(e), w)
        if t == "binary_expression":
            op = e.child_by_field_name("operator")
            if op is not None and _t(op) == "+":
                return self.text(e.child_by_field_name("left")) + self.text(e.child_by_field_name("right"))
            if op is not None and _t(op) == "??":
                a = self.text(e.child_by_field_name("left"))
                if P.static(a) and a:      # a value known here: `undefined ?? x` is x, `50 ?? x` is 50
                    return self.text(e.child_by_field_name("right")) if P.text_of(a) in ("undefined", "null") else a
            if op is not None and _t(op) in ("||", "??"):
                a, b = self.text(e.child_by_field_name("left")), self.text(e.child_by_field_name("right"))
                if P.static(b) and ENV.match(_t(e.child_by_field_name("left"))):
                    return b        # an environment override: the same on every call; the code's default stands for it
                if _DEFAULTS[0] and P.static(b) and P.text_of(b):
                    return b        # `cfg.model || DEFAULT_MODEL`: the code's default stands for a configured model
                if P.static(a) and P.static(b):
                    return max((a, b), key=lambda g: len(P.text_of(g)))
                return P.var(_t(e)[:80], w)
        if t == "ternary_expression":
            cond = self.text(e.child_by_field_name("condition")) if self.bind else []
            if cond and P.static(cond):         # a condition known here (a field the caller does not pass)
                falsy = P.text_of(cond) in ("undefined", "null", "false", "0", "")
                return self.text(e.child_by_field_name("alternative" if falsy else "consequence"))
            a, b = self.text(e.child_by_field_name("consequence")), self.text(e.child_by_field_name("alternative"))
            return P.either(a, b, _t(e)[:80], w)
        if t in ("identifier", "shorthand_property_identifier"):
            return self.name(_t(e), e)
        if t == "member_expression":
            key = _t(e).replace("?.", ".")
            head = key.split(".")
            if key in self.bind:
                return self.bind[key]
            if len(head) >= 2 and f"{head[0]}.*" in self.bind and ".".join(head[:2]) not in self.bind:
                return self.bind[f"{head[0]}.*"]        # a field the caller's object does not have
            obj = _unwrap(e.child_by_field_name("object"))
            if _t(obj) == "process.env":
                return P.unk(_t(e), w)
            # `CONFIG.openai.model` on a constant object (its own or imported), a getter included
            # (`get model() { return process.env.M || "x"; }`): the value the code writes there
            path, root_n = [], e
            while root_n is not None and root_n.type == "member_expression":
                path.insert(0, _t(root_n.child_by_field_name("property")))
                root_n = _unwrap(root_n.child_by_field_name("object"))
            if len(path) >= 2 and root_n is not None and root_n.type == "identifier" and _t(root_n) not in self.params \
                    and not self._writes(_t(root_n)):
                got = self.m.const_of(_t(root_n))
                v = _obj_path(_unwrap(got[1]), path) if got is not None else None
                if v is not None:
                    return Render(got[0], None, 1 << 60, {}, self.depth + 1).text(v)
            got = self.m.const_of(_t(obj)) if obj is not None and obj.type == "identifier" and _t(obj) not in self.params \
                and not self._writes(_t(obj)) else None
            if got is not None:
                d = _unwrap(got[1])
                if d is not None and d.type == "object":
                    v = _pairs(d).get(_t(e.child_by_field_name("property")))
                    if v is not None:
                        return Render(got[0], None, 1 << 60, {}, self.depth + 1).text(v)
                if _DEFAULTS[0] and d is not None and d.type == "call_expression":    # `const config = loadConfig(); config.model`
                    return Render(got[0], None, 1 << 60, {}, self.depth + 1)._field(d, _t(e.child_by_field_name("property")))
            if obj is not None and obj.type == "this" and _DEFAULTS[0]:
                v = _this_field(e)      # `this.model` set once in the class (a field initialiser or the constructor)
                if v is not None:
                    return Render(self.m, None, 1 << 60, {}, self.depth + 1).text(v)
            row = self._row(obj)
            if row is not None:     # `SETTINGS[model].maxTokens`: the field across the table's entries
                vals = [self.text(v) for v in (_pairs(r).get(_t(e.child_by_field_name("property"))) for r in row) if v is not None]
                if vals and len(vals) == len(row) and all(P.static(v) and P.text_of(v) for v in vals):
                    nums = [P.text_of(v).replace("_", "") for v in vals]
                    if all(x.isdigit() for x in nums):
                        return P.lit(str(max(int(x) for x in nums)), w)      # a limit chosen per call: the larger one
                    return max(vals, key=lambda v: len(P.text_of(v)))
            if obj is not None and obj.type == "identifier":
                got = self.m.imported(_t(obj))
                if got and got[1] == "*":
                    other = self.m.repo.mod(got[0])
                    prop = _t(e.child_by_field_name("property"))
                    if other is not None and prop in other.consts:
                        return Render(other, None, 1 << 60, {}, self.depth + 1).text(other.consts[prop])
            return self._fallback(e)
        if t == "subscript_expression":
            if self._few_values(e):
                return P.same(_t(e)[:80], w)    # one of a few fixed texts (`LABEL[mode]`): each value's prefix caches on its own
            return self._fallback(e)
        if t == "call_expression":
            return self.call(e)
        if t == "await_expression":
            return P.var(_t(e)[:80], w)
        if t == "array":
            out = []
            for x in e.named_children:
                out += self.text(x)
            return out
        if t == "object":
            return self.json_of(e)
        if t == "new_expression" and CLOCK.match(_t(e)):
            return P.var(_t(e)[:80], w)
        return self._fallback(e)

    def _few_values(self, e) -> bool:
        """`TABLE[key]` where TABLE is a constant object or array of a few short fixed texts (an enum's labels)."""
        t = _unwrap(e.child_by_field_name("object"))
        got = self.m.const_of(_t(t)) if t is not None and t.type == "identifier" else None
        d = _unwrap(got[1]) if got is not None else None
        if d is not None and d.type in ("satisfies_expression", "as_expression") and d.named_children:
            d = _unwrap(d.named_children[0])
        if d is None or d.type not in ("object", "array"):
            return False
        vals = [_unwrap(c.child_by_field_name("value")) if c.type == "pair" else _unwrap(c) for c in d.named_children if c.type != "comment"]
        return 0 < len(vals) <= FEW_VALUES and all(v is not None and (v.type == "string" or v.type == "template_string" and
                                                                       not any(x.type == "template_substitution" for x in v.named_children))
                                                    and len(_t(v)) <= FEW_CHARS for v in vals)

    def _row(self, obj):
        """The entries of a constant table an expression picks one of (`TABLE[key]`, or a local set once to it): a list of
        object nodes, None when it is not one."""
        o = _unwrap(obj)
        if o is not None and o.type == "identifier" and _t(o) not in self.params:
            sets = [w for w in self._writes(_t(o)) if w[0] == "set"]
            o = _unwrap(sets[0][2]) if len(sets) == 1 else None
        if o is None or o.type != "subscript_expression":
            return None
        t = _unwrap(o.child_by_field_name("object"))
        got = self.m.const_of(_t(t)) if t is not None and t.type == "identifier" else None
        d = _unwrap(got[1]) if got is not None else None
        if d is None or d.type != "object":
            return None
        rows = [_unwrap(c.child_by_field_name("value")) for c in d.named_children if c.type == "pair"]
        return rows if rows and all(r is not None and r.type == "object" for r in rows) else None

    def _template(self, e) -> list[P.Part]:
        w = self.m.where(e)
        out, pos = [], e.start_byte + 1
        for c in e.named_children:
            if c.type == "template_substitution":
                out += P.lit(_unescape(self.m.b[pos:c.start_byte].decode("utf-8", "replace")), w)
                inner = c.named_children[0] if c.named_children else None
                out += self.text(inner) if inner is not None else []
                pos = c.end_byte
        out += P.lit(_unescape(self.m.b[pos:e.end_byte - 1].decode("utf-8", "replace")), w)
        return out

    def _fallback(self, e) -> list[P.Part]:
        w = self.m.where(e)
        names = {_t(n) for n in _walk(e) if n.type in ("identifier", "shorthand_property_identifier")}
        if names & (self.params | set(self.bind)) or any(self._writes(n) for n in names):
            self.used |= names & self.params
            return P.var(_t(e)[:80], w)
        return P.unk(_t(e)[:80], w)

    def name(self, name: str, node) -> list[P.Part]:
        w = self.m.where(node)
        if name in self.bind:
            return self.bind[name]
        writes = self._writes(name)
        if writes:
            out: list[P.Part] = []
            for verb, st, val in writes:
                fresh = verb == "set" and not any(n.type == "identifier" and _t(n) == name for n in _walk(val))     # set afresh each turn
                piece = P.var(f"{name} (built in a loop)", self.m.where(st)) if not fresh and self._in_loop(st) else None
                if verb.startswith("field:"):       # a field of an object returned by a function of the repository
                    out = self._before(st, self._field, val, verb[6:])
                elif verb == "set":
                    out = piece or self._before(st, self.text, val)
                elif verb in ("add", "append"):
                    out = out + (piece or self._before(st, self.text, val))
                elif verb == "insert":
                    out = (piece or self._before(st, self.text, val)) + out
            return out
        if name in self.params:
            self.used.add(name)
            got = self._param_default(name) if _DEFAULTS[0] else None
            return got if got is not None else P.var(name, w)
        got = self.m.const_of(name)
        if got is not None:
            return Render(got[0], None, 1 << 60, {}, self.depth + 1).text(got[1])
        return P.unk(name, w)

    def call(self, e) -> list[P.Part]:
        w = self.m.where(e)
        f = _unwrap(e.child_by_field_name("function"))
        args_n = e.child_by_field_name("arguments")
        if args_n is not None and args_n.type == "template_string":       # dedent`...`, outdent`...`
            return self._template(args_n)
        args = args_n.named_children if args_n is not None else []
        ft = _t(f)
        if CLOCK.match(ft) or re.search(r"\.(toISOString|toLocaleString|toLocaleDateString|toLocaleTimeString)$", ft):
            return P.var(_t(e)[:80], w)
        if f is not None and f.type == "member_expression":
            prop = _t(f.child_by_field_name("property"))
            obj = f.child_by_field_name("object")
            if prop in ("trim", "trimStart", "trimEnd", "toString"):
                return self.text(obj)
            if prop == "join":
                items = None
                o = _unwrap(obj)
                while o is not None and o.type == "call_expression" and _t(o.child_by_field_name("function")).endswith(".filter"):
                    o = _unwrap(o.child_by_field_name("function").child_by_field_name("object"))    # [..].filter(Boolean).join()
                if o is not None and o.type == "array":
                    items = [self.text(x) for x in o.named_children]
                elif o is not None and o.type == "identifier":
                    ws = self._writes(_t(o))
                    if ws and not any(x[0].startswith("field:") for x in ws):
                        items = []
                        for verb, st, val in ws:
                            if self._in_loop(st):
                                items.append(P.var(f"{_t(o)} (built in a loop)", self.m.where(st)))
                            elif verb == "set":
                                v = _unwrap(val)
                                items = [self.text(x) for x in v.named_children] if v is not None and v.type == "array" else [self.text(val)]
                            elif verb == "append":
                                items.append(self.text(val))
                            elif verb == "insert":
                                items.insert(0, self.text(val))
                sep = self.text(args[0]) if args else P.lit(",")
                if items is not None and P.static(sep):
                    out = []
                    for i, it in enumerate(items):
                        out += (sep if i else []) + it
                    return out
                return self._fallback(e)
            if ft == "JSON.stringify" and args:
                got = self.text(args[0])
                return got if P.static(got) else P.var(_t(e)[:80], w)
            o = _unwrap(obj)
            if o is not None and o.type == "identifier":
                got = self.m.imported(_t(o))
                if got and got[1] == "*":
                    other = self.m.repo.mod(got[0])
                    if other is not None and prop in other.funcs:
                        return self._returns(other, other.funcs[prop], args)
        if f is not None and f.type == "identifier":
            nm = _t(f)
            if nm in self.m.funcs:
                return self._returns(self.m, self.m.funcs[nm], args)
            got = self.m.imported(nm)
            if got:
                other = self.m.repo.mod(got[0])
                if other is not None and got[1] in other.funcs:
                    return self._returns(other, other.funcs[got[1]], args)
            if nm in ("dedent", "outdent", "stripIndent", "stripIndents", "encodeURIComponent", "encodeURI", "String") and args:
                return self.text(args[0])
        return self._fallback(e)

    def _param_default(self, name: str):
        """A parameter's default value (`model = "x"`), else the first of the fixed values its declared type allows
        (`model: Model` with `type Model = typeof A | typeof B` or `"a" | "b"`); None when neither is written."""
        ps = self.fn.child_by_field_name("parameters") if self.fn is not None else None
        for p in (ps.named_children if ps is not None else []):
            pat = p.child_by_field_name("pattern")
            if pat is None or _t(pat) != name:
                continue
            v = p.child_by_field_name("value")
            if v is not None:
                got = Render(self.m, None, 1 << 60, {}, self.depth + 1).text(v)
                return got if P.static(got) and P.text_of(got) else None
            ann = p.child_by_field_name("type")
            tid = next((x for x in _walk(ann) if x.type == "type_identifier"), None) if ann is not None else None
            if tid is None:
                return None
            dm, d = self.m, self.m.decls().get(_t(tid))
            if d is None:
                imp = self.m.imported(_t(tid))
                dm = self.m.repo.mod(imp[0]) if imp else None
                d = dm.decls().get(imp[1]) if dm is not None else None
            u = d.child_by_field_name("value") if d is not None and d.type == "type_alias_declaration" else None
            first = u
            while first is not None and first.type == "union_type" and first.named_children:
                first = first.named_children[0]
            if first is None or first is u and u.type != "literal_type":
                return None
            if first.type == "literal_type":
                got = Render(dm, None, 1 << 60, {}, self.depth + 1).text(first.named_children[0]) if first.named_children else []
            elif first.type == "type_query" and first.named_children:
                got = Render(dm, None, 1 << 60, {}, self.depth + 1).text(first.named_children[0])
            else:
                return None
            return got if P.static(got) and P.text_of(got) else None
        return None

    def _field(self, val, key: str) -> list[P.Part]:
        v = _unwrap(val)
        if v is not None and v.type == "await_expression" and v.named_children:
            v = _unwrap(v.named_children[0])
        if v is not None and v.type == "call_expression":
            f = _unwrap(v.child_by_field_name("function"))
            an = v.child_by_field_name("arguments")
            args = an.named_children if an is not None else []
            target = None
            if f is not None and f.type == "identifier":
                if _t(f) in self.m.funcs:
                    target = (self.m, self.m.funcs[_t(f)])
                else:
                    imp = self.m.imported(_t(f))
                    om = self.m.repo.mod(imp[0]) if imp else None
                    target = (om, om.funcs[imp[1]]) if om is not None and imp[1] in om.funcs else None
            if target is not None:
                return self._returns(target[0], target[1], args, key)
        fields = _obj_fields(self, val)
        return self.text(fields[key]) if key in fields else self._fallback(val)

    def _returns(self, m: Mod, fn, args, key: str = "") -> list[P.Part]:
        if self.depth >= MAX_DEPTH:
            return P.unk(f"{_fn_name(fn)}()", self.m.where(fn))
        ps = fn.child_by_field_name("parameters") or fn.child_by_field_name("parameter")
        names = []
        if ps is not None:
            for p in (ps.named_children if ps.type == "formal_parameters" else [ps]):
                pat = p.child_by_field_name("pattern") if p.type in ("required_parameter", "optional_parameter") else p
                names.append(_t(pat) if pat is not None and pat.type == "identifier" else "")
        bind = {n: self.text(a) for n, a in zip(names, args) if n}
        r = Render(m, fn, 1 << 60, bind, self.depth + 1)
        body = fn.child_by_field_name("body")
        if body is not None and body.type not in ("statement_block",):
            return r.text(body)
        rets = [x for x in _walk(fn) if x.type == "return_statement" and _fn_of(x) == fn and x.named_children]
        tried = [x for x in rets if not any(a.type == "catch_clause" for a in _ancestors(x))]
        rets = tried or rets        # a value returned when the work failed (`catch { return '{}' }`) does not stand for it
        if not rets:
            return P.unk(f"{_fn_name(fn)}()", self.m.where(fn))
        got = []
        for ret in rets:
            r.at = ret.start_byte
            if key:         # one field of the object it returns (`return { system, prompt }`)
                fields = _obj_fields(r, ret.named_children[0])
                got.append(r.text(fields[key]) if key in fields else P.unk(f"{_fn_name(fn)}().{key}", self.m.where(fn)))
            else:
                got.append(r.text(ret.named_children[0]))
        return max(got, key=lambda g: len(P.text_of(g)))

    def json_of(self, e) -> list[P.Part]:
        w = self.m.where(e)
        named: list[P.Part] = []        # a constant named in the object (`{functionDeclarations: TOOLS}`) is sent as its text
        for n in _walk(e):
            if n.type in ("identifier", "shorthand_property_identifier", "spread_element", "call_expression", "template_substitution",
                          "member_expression"):
                if n.type == "member_expression" and n.parent is not None and n.parent.type == "call_expression":
                    continue
                if n.type == "identifier" and n.parent is not None and n.parent.type in ("pair",) and n.parent.child_by_field_name("key") is n:
                    continue
                if n.type == "identifier" and n.parent is not None and n.parent.type == "member_expression":
                    continue
                got = self.text(n) if n.type != "spread_element" else P.var(_t(n)[:80], w)
                if not P.static(got):
                    return P.var(_t(e)[:80], w)
                if n.type in ("identifier", "member_expression") and n.parent is not None and n.parent.type in ("pair", "array"):
                    named += got
        return P.lit(_t(e), w) + named

    def messages(self, e, default_role: str = "user") -> list[P.Message]:
        e = _unwrap(e)
        if e is None:
            return []
        w = self.m.where(e)
        if e.type == "array":
            out = []
            for x in e.named_children:
                inner = _unwrap(x.named_children[0]) if x.type == "spread_element" and x.named_children else None
                if inner is not None and inner.type == "identifier":
                    out += self.messages(inner, "history")      # `[...messages]`: the list it copies
                    continue
                out += [P.Message("history", P.var(_t(x)[:80], w))] if x.type == "spread_element" else self._one(x, default_role)
            return out
        if e.type == "identifier":
            nm = _t(e)
            if nm in self.bind_msgs:
                return list(self.bind_msgs[nm])
            if nm in self.bind:
                return [P.Message("history", self.bind[nm])]
            ws = self._writes(nm)
            if ws:
                out: list[P.Message] = []
                for verb, st, val in ws:
                    if self._in_loop(st):
                        out.append(P.Message("history", P.var(f"{nm} (built in a loop)", self.m.where(st))))
                    elif verb == "set":
                        out = self._before(st, self.messages, val)
                    elif verb.startswith("field:"):
                        got = self._before(st, self._field, val, verb[6:])
                        out = [P.Message("history" if not P.static(got) else default_role, got)]
                    elif verb == "append":
                        out += self._before(st, self._one, val, "user")
                    elif verb == "insert":
                        out = self._before(st, self._one, val, "user") + out
                return out
            if nm in self.params:
                self.used.add(nm)
                return [P.Message("history", P.var(nm, w))]
        got = self.text(e)
        return [P.Message("history" if not P.static(got) else default_role, got)]

    def _one(self, e, default_role: str) -> list[P.Message]:
        e = _unwrap(e)
        w = self.m.where(e)
        if e is not None and e.type == "object":
            d = _pairs(e)
            role = d.get("role")
            role = _unquote(_t(role)) if role is not None and role.type == "string" else default_role
            content = d.get("content", d.get("parts"))
            if content is None:
                return [P.Message(role, P.unk(_t(e)[:80], w))]
            c = _unwrap(content)
            if c is not None and c.type == "array":
                parts: list[P.Part] = []
                for x in c.named_children:
                    xd = _pairs(_unwrap(x)) if _unwrap(x) is not None and _unwrap(x).type == "object" else None
                    if xd is not None:
                        parts += self.text(xd["text"]) if "text" in xd else P.var("image or file part", w)
                    else:
                        parts += self.text(x)
                return [P.Message(role, parts)]
            return [P.Message(role, self.text(content))]
        if e is not None and e.type == "new_expression" and _t(e.child_by_field_name("constructor")) in LC_MSG:
            an = e.child_by_field_name("arguments")     # LangChain's `new SystemMessage(text)`, `new HumanMessage({content})`
            a0 = _unwrap(an.named_children[0]) if an is not None and an.named_children else None
            if a0 is not None and a0.type == "object" and "content" in _pairs(a0):
                a0 = _pairs(a0)["content"]
            return [P.Message(LC_MSG[_t(e.child_by_field_name("constructor"))], self.text(a0) if a0 is not None else [])]
        got = self.text(e)
        return [P.Message("history" if not P.static(got) else default_role, got)]


def _pairs(obj) -> dict:
    out = {}
    if obj is None:
        return out
    for c in obj.named_children:
        if c.type == "pair":
            out[_t(c.child_by_field_name("key")).strip("'\"")] = c.child_by_field_name("value")
        elif c.type == "shorthand_property_identifier":
            out[_t(c)] = c
    return out


def _obj_path(d, path: list[str]):
    """The value at `path` in a nested object literal (`{openai: {model: ...}}`); a getter's single returned expression."""
    for key in path:
        d = _unwrap(d)
        if d is None or d.type != "object":
            return None
        v = _pairs(d).get(key)
        if v is None:
            for c in d.named_children:
                if c.type == "method_definition" and _t(c.child_by_field_name("name")) == key and _t(c).lstrip().startswith("get "):
                    body = c.child_by_field_name("body")
                    rets = [x for x in (body.named_children if body is not None else []) if x.type != "comment"]
                    if len(rets) == 1 and rets[0].type == "return_statement" and rets[0].named_children:
                        v = rets[0].named_children[0]
        if v is None:
            return None
        d = v
    return d


def _unquote(s: str) -> str:
    if len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
        s = s[1:-1]
    return _unescape(s)


def _unescape(s: str) -> str:
    return s.replace("\\n", "\n").replace("\\t", "\t").replace("\\'", "'").replace('\\"', '"').replace("\\`", "`")


def _known(r: Render, cond):
    """A condition settled by what the caller passes (a field it leaves out reads `undefined`): True / False, else None."""
    if cond is None or not r.bind:
        return None
    got = r.text(cond)
    if not got or not P.static(got):
        return None
    return P.text_of(got) not in ("undefined", "null", "false", "0", "")


def _obj_fields(r: Render, e) -> dict:
    e = _unwrap(e)
    if e is None:
        return {}
    if e.type == "object":
        out = {}
        for c in e.named_children:
            if c.type == "spread_element" and c.named_children:
                inner = _unwrap(c.named_children[0])
                known = _known(r, inner.child_by_field_name("condition" if inner.type == "ternary_expression" else "left")) \
                    if inner is not None and inner.type in ("ternary_expression", "binary_expression") else None
                if inner is not None and inner.type == "ternary_expression":
                    for side in ("consequence", "alternative"):
                        if known is None or known == (side == "consequence"):     # a condition the caller settles
                            out.update(_obj_fields(r, inner.child_by_field_name(side)))
                elif inner is not None and inner.type == "binary_expression":       # ...(cond && {x})
                    if known is not False:
                        out.update(_obj_fields(r, inner.child_by_field_name("right")))
                else:
                    out.update(_obj_fields(r, inner))
        out.update(_pairs(e))
        return out
    if e.type in ("identifier", "shorthand_property_identifier"):
        out, writes = {}, r._writes(_t(e))
        for verb, st, val in writes:
            if verb == "set":
                out = _obj_fields(r, val)
        got = r.m.const_of(_t(e)) if not writes and r.depth <= MAX_DEPTH else None
        if got is not None:         # a module constant (`const config = {maxOutputTokens: 1024}`, imported too)
            out = _obj_fields(Render(got[0], None, 1 << 60, {}, r.depth + 1), got[1])
        return out
    if e.type == "call_expression" and _t(e.child_by_field_name("function")) == "JSON.stringify":
        a = e.child_by_field_name("arguments")
        return _obj_fields(r, a.named_children[0]) if a is not None and a.named_children else {}
    if e.type == "ternary_expression":      # `isOllama ? {model, input} : {model, input, encoding_format}`: both shapes
        a, b = _unwrap(e.child_by_field_name("consequence")), _unwrap(e.child_by_field_name("alternative"))
        if a is not None and b is not None and a.type == "object" and b.type == "object":
            return {**_obj_fields(r, b), **_obj_fields(r, a)}
    return {}


def _api(m: Mod, call) -> tuple[str, str, object]:
    """(api, how, the request object node) of a call that sends a model request."""
    f = _unwrap(call.child_by_field_name("function"))
    an = call.child_by_field_name("arguments")
    args = an.named_children if an is not None else []
    if f is None:
        return "", "", None
    if SCHEMA_BUILDER.match(_t(f)):
        return "", "", None     # a validation schema of a request (`z.object({messages: z.array(..)})`), not a request
    if _t(f) == "JSON.stringify" and (_handed_on(call) or _returned_body(call)):
        return "", "", None     # serialised for the call that sends it: that call is the site
    chain = []
    n = f
    while n is not None and n.type == "member_expression":
        chain.append(_t(n.child_by_field_name("property")))
        n = _unwrap(n.child_by_field_name("object"))
    chain.reverse()
    imp = m.imports.get(_t(f), ("", "")) if f.type == "identifier" else ("", "")
    if imp[0] == "ai" and imp[1] in AI_SDK and args:       # also under an alias: `generateText as gen`
        return "ai_sdk", "sdk", args[0]
    if imp[0] in AGENT_SDK and imp[1] == "query" and args:  # the Claude Agent SDK: the CLI it runs sends the request
        return "anthropic", "agent_sdk", args[0]
    if len(chain) >= 3 and chain[-3:-1] == ["threads", "runs"] and chain[-1] in RUNS and len(args) >= 2:
        return "openai_responses", "sdk", args[-1]      # OpenAI Assistants: a run on a thread (`runs.stream(threadId, {assistant_id})`)
    a0 = _unwrap(args[0]) if args else None
    if chain and chain[-1] == "send" and a0 is not None and a0.type == "new_expression":
        cn = _t(a0.child_by_field_name("constructor"))
        if cn in BEDROCK_CMDS and m.imports.get(cn, ("", ""))[0] == BEDROCK_PKG:
            can = a0.child_by_field_name("arguments")
            return "openai_chat", "sdk", (can.named_children[0] if can is not None and can.named_children else None)
    obj = args[0] if args else None
    keys = set(_pairs(_unwrap(obj)) if obj is not None and _unwrap(obj) is not None and _unwrap(obj).type == "object" else {})
    for k, api in CHAINS.items():
        if tuple(chain[-len(k):]) == k and (keys & NEEDS or (obj is not None and _unwrap(obj) is not None and _unwrap(obj).type == "identifier")):
            return api, "sdk", obj
    if chain and chain[-1] in ("chat", "chatStream") and {"model", "messages"} <= keys and \
            re.search(r"""['"](?:ollama(?:/browser)?|cohere-ai)['"]""", m.src):
        return "openai_chat", "sdk", obj     # ollama-js `ollama.chat({model, messages})`, cohere-ai v2 `cohere.chat({model, messages})`
    if chain and chain[-1] in ("generateContent", "generateContentStream") and re.search(r"@google/(genai|generative-ai)", m.src):
        return "gemini", "sdk", obj
    for i, a in enumerate(args[:2]):    # `withRetry(client.messages.create, {...})`: an SDK method handed to a helper, the request after it
        ua = _unwrap(a)
        if ua is None or ua.type != "member_expression" or i + 1 >= len(args):
            continue
        ch, n = [], ua
        while n is not None and n.type == "member_expression":
            ch.append(_t(n.child_by_field_name("property")))
            n = _unwrap(n.child_by_field_name("object"))
        ch.reverse()
        nxt = _unwrap(args[i + 1])
        for k, api in CHAINS.items():
            if tuple(ch[-len(k):]) == k and nxt is not None and nxt.type in ("object", "identifier"):
                return api, "sdk", args[i + 1]
    # any other call: an argument written as a model API's URL, or a body serialised for HTTP shaped like a model request
    # (`fetch(endpoint, {body: JSON.stringify(payload)})`, a helper of the repository: `send(url, {...})`, `buscar(name, url, {...})`)
    if not args or _shown(call) or _route(args):
        return "", "", None
    r = Render(m, _fn_of(call), call.start_byte)
    if _get(r, f, args):
        return "", "", None     # a GET sends no request body: it reads something back, it does not ask a model
    body = _body(r, args)
    if body is not None and _embed_body(r, body, call):
        return "embeddings", "http", body
    if re.search(r"(?i)(fetch|post|request|send)\w*$", _t(f)) or body is not None:
        # a repository helper or fetch handed an embeddings URL and the texts (`post(f, `${base}/embeddings`, h, {model, input})`)
        for a in args:
            ua = _unwrap(a)
            if ua is not None and ua.type in ("string", "template_string", "binary_expression", "identifier", "member_expression") and \
                    EMBED_URL.search(_url_text(r, a)):
                eb = next((x for x in args if _unwrap(x) is not None and _unwrap(x).type == "object" and
                           ({"input", "requests", "content", "prompt", "texts"} & set(_obj_fields(r, _unwrap(x))))), None)
                if eb is not None or body is not None:
                    return "embeddings", "http", eb if eb is not None else body
    for a in args:
        if _unwrap(a) is not None and _unwrap(a).type in ("string", "template_string", "binary_expression", "identifier", "member_expression"):
            txt = _url_text(r, a)
            for rx, api in ENDPOINTS:
                if rx.search(txt) and (body is not None or re.search(r"(?i)(fetch|post|request|send)\w*$", _t(f))):
                    return api, "http", body
            if body is not None and re.search(r"/responses(?![\w/-])", txt) and {"model", "input"} <= set(_obj_fields(r, body)):
                return "openai_responses", "http", body     # `${base}/responses` (base from settings) with a Responses body
    if body is not None and not re.search(r"(?i)sign|hash|digest|log|trace|debug|cache|key", _t(f).split(".")[-1]):
        # a repository's HTTP helper handed an options object: `execute({url: `${base}/chat/completions`, method: "POST", body})`;
        # a path joined as its own argument (`joinUrl(base, "chat/completions")`) counts as the URL's end
        for a in args:
            u = _unwrap(a)
            fl = _obj_fields(r, u) if u is not None and u.type == "object" else {}
            uv = next((fl[k] for k in ("url", "endpoint", "uri") if k in fl), None)
            if uv is None or "body" not in fl:
                continue
            txt = _url_text(r, uv) + " " + re.sub(r"(?<=[\"'`])(?=(?:v1/)?(?:chat/completions|messages|responses)\b|api/(?:chat|generate)\b)", "/", _t(uv))
            for rx, api in ENDPOINTS:
                if rx.search(txt):
                    return api, "http", body
    if body is not None:
        api = _shape(set(_obj_fields(r, body)))
        if api:
            return api, "http", body
    return "", "", None


def _url_text(r: "Render", a) -> str:
    """A URL's text as written: its fixed parts with `{}` where a value goes (`${base()}/api/chat` -> `{}/api/chat`), and the
    expression itself."""
    out = "".join(p.text if p.kind == P.LIT else "{}" for p in r.text(a)) + " " + _t(a)
    u = _unwrap(a)
    if u is not None and u.type == "identifier" and not re.search(r"/\w", out):
        # a URL kept in a closure's outer function (`const url = `${base}/api/chat`; const post = () => fetch(url, ..)`)
        for anc in _ancestors(u):
            if anc.type not in FN_TYPES:
                continue
            d = _decls(anc).get(_t(u))       # the first declaration of the name in the function, in source order
            if d is not None and d[0] < u.start_byte:
                return out + " " + d[1]
    return out


_DECLS: dict = {}


def _decls(fn) -> dict:
    """name -> (start byte, value text) of the first `name = value` declarator in a function, read once per function: a
    file that is one huge function (a bundle, an IIFE) is otherwise walked again for every call in it."""
    key = (fn.id, fn.start_byte, fn.end_byte)
    got = _DECLS.get(key)
    if got is None:
        got = {}
        for d in _walk(fn):
            if d.type == "variable_declarator" and d.child_by_field_name("value") is not None:
                got.setdefault(_t(d.child_by_field_name("name")), (d.start_byte, _t(d.child_by_field_name("value"))))
        _DECLS[key] = got
    return got


def _returned_body(call) -> bool:
    """`const body = (x) => JSON.stringify({...})`: a body builder; the call that sends what it returns is the site, when
    the same function sends it (a `fetch` in the function around the builder)."""
    p = call.parent
    while p is not None and p.type == "parenthesized_expression":
        p = p.parent
    if p is None or p.type != "arrow_function" or p.child_by_field_name("body") is None:
        return False
    outer = _fn_of(p)
    return outer is not None and bool(re.search(r"\b(fetch\w*|axios\.post|\w*[pP]ost)\s*\(", _t(outer)))


def _builder_body(b):
    """`body: body(think)` where `const body = (t) => JSON.stringify({...})` is declared in a function around the call: the
    object it serialises."""
    fn = b.child_by_field_name("function") if b is not None and b.type == "call_expression" else None
    if fn is None or fn.type != "identifier":
        return None
    for anc in _ancestors(b):
        if anc.type not in FN_TYPES:
            continue
        for d in _walk(anc):
            if d.type == "variable_declarator" and _t(d.child_by_field_name("name")) == _t(fn) and d.start_byte < b.start_byte:
                v = _unwrap(d.child_by_field_name("value"))
                body = _unwrap(v.child_by_field_name("body")) if v is not None and v.type == "arrow_function" else None
                if body is not None and body.type == "call_expression" and _t(body.child_by_field_name("function")) == "JSON.stringify":
                    an = body.child_by_field_name("arguments")
                    return an.named_children[0] if an is not None and an.named_children else None
                return None
    return None


def _route(args) -> bool:
    """`app.post('/v1/chat/completions', auth, async (req, res) => {...})`: the program's own route (a path, then a handler
    function), which serves requests rather than sends them. A request is sent with a body or options, never a handler."""
    first = _unwrap(args[0]) if args else None
    if first is None or first.type not in ("string", "template_string") or not _t(first).strip("'\"`").startswith("/"):
        return False
    def fn_like(a):
        u = _unwrap(a)
        while u is not None and u.type == "call_expression":     # asyncHandler(async (req, res) => ...)
            an = u.child_by_field_name("arguments")
            u = _unwrap(an.named_children[0]) if an is not None and an.named_children else None
        return u is not None and u.type in ("arrow_function", "function_expression", "function")
    return any(fn_like(a) for a in args[1:])


def _shown(call) -> bool:
    """A call whose value is text shown to a person, not a request sent: written inside a template string or a string
    joined with `+` (a code example: `--data '${JSON.stringify({model, messages})}'`), or in a JSX expression of the same
    function (`<CodeBlock code={curl(url, body)} />`; an event handler is a function of its own)."""
    for a in _ancestors(call):
        if a.type in FN_TYPES or a.type.endswith("statement"):
            return False
        if a.type in ("template_string", "jsx_expression"):
            return True
        if a.type == "binary_expression" and any(c.type in ("string", "template_string") for c in a.named_children):
            return True
    return False


def _get(r: "Render", f, args) -> bool:
    """`axios.get(url)`, `http.get(...)`, or `fetch(url, {method: "GET"})`."""
    if f is not None and f.type == "member_expression" and _t(f.child_by_field_name("property")).lower() == "get":
        return True
    for a in args[1:3]:
        method = _obj_fields(r, a).get("method") if _unwrap(a) is not None and _unwrap(a).type in ("object", "identifier") else None
        if method is not None and _unquote(_t(method)).upper() == "GET":
            return True
    return False


def _short_label(v) -> bool:
    u = _unwrap(v)
    return u is not None and u.type == "string" and len(_unquote(_t(u))) < LABEL_CHARS


def _handed_on(call) -> bool:
    """A call written inside another call's arguments (in the same statement); not `new Request(url, {body})`, which is
    not read as a site of its own."""
    for a in _ancestors(call):
        if a.type == "arguments":
            return a.parent is not None and a.parent.type == "call_expression"
        if a.type.endswith(("statement", "declaration", "declarator")) or a.type in FN_TYPES:
            return False
    return False


EMBED_KEYS = {"model", "input", "encoding_format", "dimensions", "user", "truncate", "keep_alive", "options", "input_type",
              "embedding_types", "truncation", "task"}


def _embed_body(r: "Render", body, call) -> bool:
    """A body of an embeddings request (OpenAI-compatible `/embeddings`, Ollama `/api/embed`): `model` and `input` and
    nothing a chat or Responses request carries, with an embeddings-only key or the word embed in the URL or function."""
    keys = set(_obj_fields(r, body))
    if not ({"model", "input"} <= keys and keys <= EMBED_KEYS):
        return False
    if keys & {"encoding_format", "dimensions", "input_type", "embedding_types"}:
        return True
    fn = _fn_of(call)
    return bool(re.search(r"(?i)embed", _t(call)[:300] + " " + (_fn_name(fn) if fn is not None else "") + " " + r.m.rel))


def _shape(keys: set) -> str:
    if "messages" in keys and ({"model", "max_tokens", "max_completion_tokens", "temperature", "stream"} & keys):
        return "anthropic" if "system" in keys else "openai_chat"
    if "contents" in keys and ({"generationConfig", "systemInstruction", "system_instruction", "safetySettings"} & keys or len(keys) <= 3):
        return "gemini"
    if "input" in keys and "model" in keys and ({"instructions", "max_output_tokens", "reasoning", "text"} & keys):
        return "openai_responses"
    return ""


def _this_field(e):
    """The one value `this.<name>` is given in its class: a field initialiser (`model = "x"`) or one assignment in the
    constructor (`this.model = process.env.M || DEFAULT_MODEL`); None when set elsewhere too or more than once."""
    name = _t(e.child_by_field_name("property"))
    cls = next((a for a in _ancestors(e) if a.type == "class_body"), None)
    if cls is None:
        return None
    vals = []
    for c in cls.named_children:
        if c.type in ("public_field_definition", "field_definition") and _t(c.child_by_field_name("name")) == name:
            if c.child_by_field_name("value") is not None:
                vals.append(c.child_by_field_name("value"))
    for x in _walk(cls):
        if x.type == "assignment_expression":
            lh = _unwrap(x.child_by_field_name("left"))
            if lh is not None and lh.type == "member_expression" and _t(lh.child_by_field_name("object")) == "this" and \
                    _t(lh.child_by_field_name("property")) == name:
                fn = _fn_of(x)
                if fn is None or fn.type != "method_definition" or _t(fn.child_by_field_name("name")) != "constructor":
                    return None
                vals.append(x.child_by_field_name("right"))
    return vals[0] if len(vals) == 1 else None


def _returned_obj(m: Mod, e):
    """`JSON.stringify(this.buildBody(req))` / `JSON.stringify(makeBody(req))`: the object literal a method of the same
    class, or a function of the same file, returns (its one `return {...}` or an arrow's object body); else the node."""
    u = _unwrap(e)
    f = u.child_by_field_name("function") if u is not None and u.type == "call_expression" else None
    if f is None:
        return e
    name, fn = "", None
    if f.type == "identifier":
        name = _t(f)
        fn = m.funcs.get(name)
    elif f.type == "member_expression" and _t(f.child_by_field_name("object")) == "this":
        name = _t(f.child_by_field_name("property"))
        cls = next((a for a in _ancestors(u) if a.type == "class_body"), None)
        fn = next((c for c in (cls.named_children if cls is not None else []) if c.type == "method_definition" and
                   _t(c.child_by_field_name("name")) == name), None)
    body = fn.child_by_field_name("body") if fn is not None else None
    b = _unwrap(body)
    if b is not None and b.type == "object":
        return b
    rets = [x for x in _walk(body) if x.type == "return_statement" and _fn_of(x) == fn] if body is not None else []
    vals = [_unwrap(x.named_children[0]) if x.named_children else None for x in rets]
    if len(vals) == 1 and vals[0] is not None and vals[0].type == "object":
        return vals[0]
    return e


def _body(r: Render, args):
    """The request body of a call: an options object's `body: JSON.stringify(x)`, a serialised argument, or an object
    argument shaped like a model request."""
    for a in args:
        u = _unwrap(a)
        if u is None:
            continue
        if u.type == "call_expression" and _t(u.child_by_field_name("function")) == "JSON.stringify":
            an = u.child_by_field_name("arguments")
            return _returned_obj(r.m, an.named_children[0]) if an is not None and an.named_children else None
        f = _obj_fields(r, u) if u.type in ("object", "identifier") else {}
        if "body" in f:
            b = _unwrap(f["body"])
            if b is not None and b.type == "call_expression" and _t(b.child_by_field_name("function")) == "JSON.stringify":
                an = b.child_by_field_name("arguments")
                return _returned_obj(r.m, an.named_children[0]) if an is not None and an.named_children else None
            built = _builder_body(b)
            return built if built is not None else f["body"]
        if f and _shape(set(f)):
            return u
    return None


SCHEMA_KEYS = ("response_format", "output_config", "output", "schema", "responseSchema", "response_schema", "responseJsonSchema",
               "format", "text", "experimental_output")
_Z_SCALAR = {"number": "number", "int": "integer", "boolean": "boolean", "bigint": "integer", "date": "string", "null": "null",
             "string": "string", "literal": "enum", "enum": "enum", "nativeEnum": "enum"}


def _plain(r: Render, e, depth: int = 0):
    """A literal (an object, an array, a constant, a zod schema) as plain data; None when it is not one."""
    e = _unwrap(e)
    if e is None or depth > 40:     # a modifier chain (`.min(1).max(40)`) costs a level per call
        return None
    t = e.type
    if t == "object":
        return {k: _plain(r, v, depth + 1) for k, v in _pairs(e).items()}
    if t == "array":
        return [_plain(r, x, depth + 1) for x in e.named_children]
    if t == "string":
        return _unquote(_t(e))
    if t == "number":
        try:
            return int(_t(e))
        except ValueError:
            return None
    if t in ("true", "false"):
        return t == "true"
    if t == "identifier":
        if _t(e) in r.m.consts:
            return _plain(Render(r.m, None, 10**9, {}, r.depth + 1), r.m.consts[_t(e)], depth + 1)
        got = r.m.imported(_t(e))
        if got:
            other = r.m.repo.mod(got[0])
            if other is not None and got[1] in other.consts:
                return _plain(Render(other, None, 10**9, {}, r.depth + 1), other.consts[got[1]], depth + 1)
        return None
    if t == "call_expression":
        f = e.child_by_field_name("function")
        a = e.child_by_field_name("arguments")
        args = a.named_children if a is not None else []
        name = _t(f).split(".")[-1] if f is not None else ""
        if f is not None and f.type == "member_expression":
            base_node = f.child_by_field_name("object")
            if _t(base_node) in ("z", "zod"):                   # z.object({...}), z.string(), z.array(x)
                if name == "object" and args:
                    props = _plain_props(r, args[0], depth)
                    return {"type": "object", "properties": props} if props is not None else None
                if name == "array" and args:
                    return {"type": "array", "items": _plain(r, args[0], depth + 1)}
                if name in ("union", "discriminatedUnion") and args:     # one of the listed shapes: the largest bounds it
                    alts = _plain(r, args[-1], depth + 1)
                    return {"anyOf": alts} if isinstance(alts, list) and alts and all(isinstance(x, dict) for x in alts) else None
                if name in _Z_SCALAR:
                    return {"enum": [1]} if _Z_SCALAR[name] == "enum" else {"type": _Z_SCALAR[name]}
                return None
            base = _plain(r, base_node, depth + 1)                # chained: .max(n), .optional(), .describe(...)
            if isinstance(base, dict):
                n = _plain(r, args[0], depth + 1) if args else None
                if name in ("max", "length") and isinstance(n, int):
                    return {**base, ("maxItems" if base.get("type") == "array" else "maxLength"): n}
                if name in ("optional", "nullable", "nullish", "describe", "default", "min", "trim", "int", "positive", "catch", "nonnegative",
                            "negative", "nonpositive", "finite", "regex", "email", "url", "uuid", "nonempty", "refine", "strict", "passthrough",
                            "toLowerCase", "toUpperCase", "startsWith", "endsWith", "includes", "datetime"):
                    return base
                if name == "array":
                    return {"type": "array", "items": base}
        if name in ("object", "array") and args and _t(f).startswith("Output."):     # ai-sdk Output.object({ schema })
            got = _plain(r, args[0], depth + 1)
            return got.get("schema") if isinstance(got, dict) else None
        if name in ("jsonSchema", "zodResponseFormat", "zodToJsonSchema", "zodTextFormat", "toJSONSchema") and args:
            return _plain(r, args[0], depth + 1)
    return None


def _plain_props(r: Render, e, depth: int):
    e = _unwrap(e)
    if e is None or e.type != "object":
        return None
    return {k: _plain(r, v, depth + 1) for k, v in _pairs(e).items()}


def _schema(r: Render, fields: dict):
    """The JSON schema of a structured reply, as plain data, from the request's fields; None when none is read."""
    def find(x, depth=0):
        if not isinstance(x, dict) or depth > 4:
            return None
        if isinstance(x.get("properties"), dict) or x.get("type") in ("object", "array"):
            return x
        for k in ("json_schema", "schema", "format", "jsonSchema"):
            got = find(x.get(k), depth + 1)
            if got is not None:
                return got
        return None
    for k in SCHEMA_KEYS:
        if k in fields:
            got = find(_plain(r, fields[k]))
            if got is not None:
                return got
    return None


def _request(r: Render, call, api: str, how: str, obj) -> dict:
    fields = _obj_fields(r, obj) if obj is not None else {}
    bedrock = "inferenceConfig" in fields or "modelId" in fields
    for sub in ("config", "generationConfig", "generation_config", "options", "providerOptions", "inferenceConfig"):
        if sub in fields:
            for k, v in _obj_fields(r, fields[sub]).items():
                fields.setdefault(k, v)
    if how == "agent_sdk":
        fields = _agent_fields(r, fields)
    msgs: list[P.Message] = []
    tools = fields.get("tools") or fields.get("functions")
    if tools is not None:
        msgs.append(P.Message("tools", r.text(tools)))
    if api == "gemini":
        si = fields.get("systemInstruction") or fields.get("system_instruction")
        if si is not None:
            msgs.append(P.Message("system", _sys_parts(r, si)))
        if "contents" in fields:
            msgs += r.messages(fields["contents"])
        elif "input" in fields:     # the Interactions API: `input` is the prompt text or a list of turns
            msgs += r.messages(fields["input"])
        elif obj is not None and not fields:
            msgs.append(P.Message("user", r.text(obj)))
    elif api in ("anthropic", "ai_sdk"):
        if "system" in fields:
            msgs.append(P.Message("system", _sys_parts(r, fields["system"])))
        if "messages" in fields:
            msgs += r.messages(fields["messages"])
        if "prompt" in fields:
            msgs.append(P.Message("user", r.text(fields["prompt"])))
    elif api == "openai_responses":
        if "instructions" in fields:
            msgs.append(P.Message("system", r.text(fields["instructions"])))
        msgs += r.messages(fields.get("input"))
    else:
        if bedrock and "system" in fields:      # Bedrock Converse: `system: [{text}]` beside the messages
            msgs.append(P.Message("system", _sys_parts(r, fields["system"])))
        msgs += r.messages(fields.get("messages"))
    if bedrock and "model" not in fields and "modelId" in fields:
        fields["model"] = fields["modelId"]
    _DEFAULTS[0] = True
    try:
        model_parts = r.text(fields["model"]) if "model" in fields else []
    finally:
        _DEFAULTS[0] = False
    model = P.text_of(model_parts) if model_parts and P.static(model_parts) else ""
    mu = _unwrap(fields.get("model"))
    if not model and mu is not None and mu.type == "binary_expression" and _t(mu.child_by_field_name("operator")) in ("||", "??"):
        dflt = r.text(mu.child_by_field_name("right"))     # `cfg.model || DEFAULT_MODELS.x`: the code's default stands for a configured model
        model = P.text_of(dflt) if P.static(dflt) else ""
    if not model and "model" in fields:     # ai sdk: openai("gpt-4o-mini"), anthropic('claude-...')
        mm = re.search(r"\(\s*['\"`]([\w./:-]+)['\"`]", _t(fields["model"]))
        model = mm.group(1) if mm else ""
        if model and re.search(r"\.languageModel\(", _t(fields["model"])):
            model = model.split(":", 1)[-1]     # a provider registry's `registry.languageModel("openai:gpt-4o")`
        if not model and mu is not None and mu.type == "call_expression":
            model = _factory_returns(r.m, mu)   # `model: getModel()`, a function of the repository returning `openai("gpt-4o")`
        if not model and mu is not None and mu.type == "call_expression":
            # `model(SUMMARY_MODEL)`, `openai(MODELS.fast)`: a provider or a repository helper handed a model id the code names
            an = mu.child_by_field_name("arguments")
            a0 = an.named_children[0] if an is not None and an.named_children else None
            if a0 is not None and a0.type in ("identifier", "member_expression"):
                got = r.text(a0)
                model = P.text_of(got) if got and P.static(got) else ""
                model = model if re.fullmatch(r"[\w./:-]{3,80}", model or "") else ""
    if not model and api == "gemini" and call.type == "call_expression":     # REST: `.../models/gemini-2.5-flash:generateContent`
        an = call.child_by_field_name("arguments")
        for a in (an.named_children[:1] if an is not None else []):
            mm = GEMINI_URL_MODEL.search(P.text_of(r.text(a)) + " " + _t(a))
            model = mm.group(1) if mm else ""
    cap_key = next((k for k in CAP_KEYS if k in fields), "")
    r.knobs = {_t(n) for k in ("model", cap_key) if k and k in fields for n in _walk(fields[k])
               if n.type in ("identifier", "shorthand_property_identifier")} & r.params
    cap = _cap(r, fields[cap_key]) if cap_key else None
    low = _cap(r, fields[cap_key], low=True) if cap_key else None
    struct = [k for k in STRUCT_KEYS if k in fields]
    if "output_config" in fields and re.search(r"\bformat\b", _t(fields["output_config"])):
        struct.append("output_config.format")      # Anthropic's JSON-schema output
    if "format" in fields and not re.fullmatch(r"\s*(null|undefined|false|''|\"\")?\s*", _t(fields["format"])):
        struct.append("format")                     # Ollama's JSON or JSON-schema output
    if call.type != "call_expression":
        return ""
    f = _t(call.child_by_field_name("function"))
    if re.search(r"(generateObject|streamObject|\.parse)$", f):
        struct.append("object")
    rmt = fields.get("responseMimeType") or fields.get("response_mime_type")
    if rmt is not None and "json" in _t(rmt):
        struct.append("responseMimeType")
    stream = ("stream" in fields and _t(fields["stream"]) == "true") or bool(re.search(r"(stream\w*)$", f, re.I)) or \
        bool(re.search(r"\bnew\s+\w*StreamCommand\(|/converse-stream\b", _t(call)[:300]))
    tkeys = [k for k in ("thinking", "reasoning_effort", "reasoningEffort", "reasoning", "thinkingConfig", "thinking_config",
                         "maxThinkingTokens", "effort", "chat_template_kwargs") if k in fields and (k not in ("maxThinkingTokens", "effort") or how == "agent_sdk")
             and (k != "chat_template_kwargs" or "thinking" in _t(fields[k]))]
    thinking = [k for k in tkeys if not THINK_OFF.search(_t(fields[k]))]
    return {"msgs": msgs, **({"provider": "aws-bedrock"} if bedrock else {}), "thinking_off": bool(tkeys) and not thinking, "model": model, "cap": cap,
            **({"cap_low": low} if low is not None and low != cap else {}), "cap_key": cap_key, "cap_given": bool(cap_key), "structured": struct, "stream": stream,
            "thinking": thinking, "schema": _schema(r, fields), "cache_control": how == "agent_sdk" or "cache_control" in _t(call) or any("cache_control" in _t(v) or "cacheControl" in _t(v)
                                                                                    for v in fields.values())}


def _factory_returns(m: Mod, call) -> str:
    """The one model id a factory function of the repository returns as written (`return openai("gpt-4o-mini")`,
    `return registry.languageModel("anthropic:claude-...")`); '' when it returns none or several."""
    d = _fn_def(m, call.child_by_field_name("function"))
    if d is None:
        return ""
    got = set()
    for r in _walk(d[1]):
        if r.type == "return_statement" and r.named_children and _same(_fn_of(r), d[1]):
            mm = re.search(r"^\s*(?:await\s+)?[\w.]+\(\s*['\"`]([\w./:-]{3,80})['\"`]\s*[,)]", _t(r.named_children[0]))
            got.add(mm.group(1).split(":", 1)[-1] if mm and "languageModel" in _t(r.named_children[0]) else mm.group(1) if mm else "")
    return got.pop() if len(got) == 1 else ""


def _agent_fields(r: Render, fields: dict) -> dict:
    """A Claude Agent SDK request's options in the shape of a Messages request: `systemPrompt` as `system` (a preset's
    `append` after the CLI's own prompt), the CLI's output limit from `env`, `outputFormat` as structured output."""
    out = {k: v for k, v in fields.items() if k not in ("system", "messages")}
    sp = _unwrap(fields.get("systemPrompt"))
    if sp is not None:
        out["system"] = _pairs(sp).get("append", sp) if sp.type == "object" else sp
    env = _obj_fields(r, fields["env"]) if fields.get("env") is not None else {}
    if AGENT_CAP in env:
        out[AGENT_CAP] = env[AGENT_CAP]
    if "outputFormat" in fields:
        out["output"] = fields["outputFormat"]
    return out


def _cap(r: Render, e, low: bool = False) -> int | None:
    u = _unwrap(e)
    if u is not None and u.type == "ternary_expression":   # a limit chosen per call: the larger one (`low`: the smaller one)
        both = [_cap(r, u.child_by_field_name("consequence"), low), _cap(r, u.child_by_field_name("alternative"), low)]
        return (min if low else max)(both) if None not in both else None
    if low and u is not None and u.type == "identifier" and _t(u) not in r.params:
        ws = r._writes(_t(u))       # `const maxTokens = isAudio ? 4000 : 300` written once before the request
        if len(ws) == 1 and ws[0][0] == "set" and _unwrap(ws[0][2]) is not None and _unwrap(ws[0][2]).type == "ternary_expression":
            return _cap(r, ws[0][2], low=True)
    parts = r.text(e)
    cv = P.text_of(parts)
    return int(cv) if cv.isdigit() and P.static(parts) else None


def _sys_parts(r: Render, e) -> list[P.Part]:
    u = _unwrap(e)
    if u is not None and u.type == "array":
        out = []
        for b in u.named_children:
            d = _pairs(_unwrap(b)) if _unwrap(b) is not None and _unwrap(b).type == "object" else None
            out += r.text(d["text"]) if d and "text" in d else r.text(b)
        return out
    if u is not None and u.type == "object":
        d = _pairs(u)
        if "parts" in d:
            pu = _unwrap(d["parts"])
            out = []
            for b in (pu.named_children if pu is not None and pu.type == "array" else []):
                bd = _pairs(_unwrap(b)) if _unwrap(b) is not None and _unwrap(b).type == "object" else {}
                out += r.text(bd["text"]) if "text" in bd else P.unk("part", r.m.where(b))
            return out
    return r.text(e)


def _usage(m: Mod, fn, call, caller: bool = False) -> dict:
    body = _t(fn) if fn is not None else m.src
    after = m.b[call.start_byte:(fn.end_byte if fn is not None else len(m.b))].decode("utf-8", "replace")
    ret = any(a.type == "return_statement" for a in _ancestors(call) if fn is None or a.start_byte >= fn.start_byte) and \
        next((a for a in _ancestors(call) if a.type in ("return_statement",) + FN_TYPES), None) is not None and \
        next((a for a in _ancestors(call) if a.type in ("return_statement",) + FN_TYPES)).type == "return_statement"
    target = ""
    decl = next((a for a in _ancestors(call) if a.type in ("variable_declarator", "statement_block")), None)
    if decl is not None and decl.type == "variable_declarator":
        nm = decl.child_by_field_name("name")
        target = _t(nm) if nm is not None and nm.type == "identifier" else _picked(nm)
    if target and fn is not None:
        ret = ret or bool(re.search(rf"return\s+(await\s+)?{re.escape(target)}(\.finalMessage\(\)|\.finalChatCompletion\(\))?\s*;?\s*(\n|$|\}})", body))
    if fn is not None and not ret:      # the reply's text handed back with why it stopped: the caller decides
        ret = any(x.type == "return_statement" and _same(_fn_of(x), fn) and FINISH.search(_t(x)) for x in _walk(fn))
    return {"finish_checked": P.finish_checked(body, FINISH) or _checked_by_helper(m, fn), "text_used": bool(TEXT_USE.search(after)), "parsed": bool(PARSE.search(after)),
            "returns_reply": ret, "reply_name": target, "on_cut": _on_cut(m, fn, call, caller), "json": _json_text(m, fn, call, target)}


REPLY_FIELDS = ("text", "object", "content", "output_text", "outputText", "output", "response", "message")


def _picked(pat) -> str:
    """The name a reply's text is taken into by destructuring (`const { text } = await generateText(..)`, `{ text: raw }`)."""
    if pat is None or pat.type != "object_pattern":
        return ""
    got = {}
    for c in pat.named_children:
        if c.type == "shorthand_property_identifier_pattern":
            got[_t(c)] = _t(c)
        elif c.type == "pair_pattern" and c.child_by_field_name("value") is not None and c.child_by_field_name("value").type == "identifier":
            got[_unquote(_t(c.child_by_field_name("key")))] = _t(c.child_by_field_name("value"))
    return next((got[k] for k in REPLY_FIELDS if k in got), "")


def _json_unasked(msgs, usage: dict, m: Mod, fn, call) -> bool:
    """The prompt is all read (written text and values, nothing unknown), it never mentions JSON, and the parse of the
    reply sits in a try whose catch goes on: an opportunistic first attempt on a reply the prompt asks for in another
    format (lines, a list), not a JSON reply parsed from free text."""
    js = usage.get("json")
    if not js or fn is None:
        return False
    parts = [p for msg in msgs if msg.role in ("system", "user", "developer") for p in msg.parts]
    lit = " ".join(p.text for p in parts if p.kind == P.LIT)
    if not parts or any(p.kind == P.UNK for p in parts) or len(lit) < 80 or re.search(r"(?i)json|\{\s*['\"]", lit):
        return False
    n = next((c for c in _walk(fn) if c.type == "call_expression" and c.start_point[0] + 1 == js.get("line") and
              J.is_json_call(_t(c.child_by_field_name("function")))), None)
    return n is not None and _bad(fn, n) == "default"


def _json_text(m: Mod, fn, call, target: str) -> dict | None:
    """The first parse of the reply's text as JSON after the call in the same function (JSON.parse, a repository helper
    named for it), when its argument reads the reply (the name it was kept in, or its text): jsontext.info."""
    if fn is None or call.type != "call_expression":
        return None
    for n in _walk(fn):
        if n.type != "call_expression" or n.start_byte < call.start_byte or n == call:
            continue
        nf = _t(n.child_by_field_name("function"))
        an = n.child_by_field_name("arguments")
        args = [a for a in (an.named_children if an is not None else []) if a.type != "comment"]
        if not args or not J.is_json_call(nf):
            continue
        inside = args[0].start_byte <= call.start_byte < args[0].end_byte
        if n.start_byte < call.end_byte and not inside:
            continue
        before = m.b[fn.start_byte:n.start_byte].decode("utf-8", "replace")
        arg = _t(args[0])
        seen = arg + " " + J.assignments(before, set(re.findall(r"\b[A-Za-z_$][\w$]*\b", arg)[:6]))
        if not (inside or (target and re.search(rf"\b{re.escape(target)}\b", seen)) or TEXT_USE.search(seen)):
            continue
        got = J.info(m.rel, n.start_point[0] + 1, arg, before, "", nf, target or "")
        if got is not None:
            return got
    return None


def _checked_by_helper(m: Mod, fn) -> bool:
    """Why the reply stopped handed to a function of the repository that tests it (`validate(text, call.finishReason)`)."""
    for n in _walk(fn) if fn is not None else []:
        if n.type != "call_expression":
            continue
        an = n.child_by_field_name("arguments")
        if an is None or not FINISH.search(_t(an)):
            continue
        f = _unwrap(n.child_by_field_name("function"))
        nm = _t(f) if f is not None and f.type == "identifier" else ""
        target = m.funcs.get(nm) if nm else None
        if target is None and nm:
            imp = m.imported(nm)
            om = m.repo.mod(imp[0]) if imp else None
            target = om.funcs.get(imp[1]) if om is not None else None
        if target is not None and P.finish_checked(_t(target), FINISH):
            return True
    return False


def _on_cut(m: Mod, fn, call, caller: bool = False) -> str:
    """As the Python reader: `fails` (JSON.parse or a schema's .parse with no catch, or a catch that throws), `default` (a
    catch that goes on without it), `parse` (generateObject / a schema-parsing SDK call: throws on a cut reply), ''."""
    if call.type != "call_expression":
        return ""
    f = _t(call.child_by_field_name("function"))
    if not caller and re.search(r"(generateObject|streamObject|\.parse)$", f):     # a caller calls the repository's wrapper, not the SDK
        # the SDK throws on a cut reply; a catch that repairs the JSON (jsonrepair) goes on with a partial object, silently
        return "default" if _repairs_on_error(m, fn, call) else "parse"
    if fn is None:
        return ""
    worst = ""
    for n in _walk(fn):
        if n.type != "call_expression" or n.start_byte < call.end_byte:
            continue
        nf = _t(n.child_by_field_name("function"))
        if not re.search(r"(^JSON\.parse|\.parse|parseJSON|jsonrepair|safeParse)$", nf):
            continue
        if nf.endswith("safeParse"):
            worst = worst or "default"
            continue
        t = next((a for a in _ancestors(n) if a.type == "try_statement" and a.start_byte >= fn.start_byte), None)
        body = t.child_by_field_name("body") if t is not None else None
        if t is None or body is None or not (body.start_byte <= n.start_byte < body.end_byte):
            return "fails"
        handler = t.child_by_field_name("handler")
        if handler is None or any(x.type == "throw_statement" for x in _walk(handler)):
            return "fails"
        worst = "default"
    return worst


REPAIR = re.compile(r"(?i)\bjson_?repair|repair_?json|\bjsonrepair|\bjson5\.parse|\bHjson\.parse")


def _repairs_on_error(m: Mod, fn, call) -> bool:
    """The call sits in a try whose catch repairs the reply's JSON and goes on: a repair library in the handler, or in a
    function of the same file the handler calls (`this.handleError(error)`)."""
    t = next((a for a in _ancestors(call) if a.type == "try_statement" and (fn is None or a.start_byte >= fn.start_byte)), None)
    body = t.child_by_field_name("body") if t is not None else None
    handler = t.child_by_field_name("handler") if t is not None else None
    if body is None or handler is None or not (body.start_byte <= call.start_byte < body.end_byte):
        return False
    if REPAIR.search(_t(handler)):
        return True
    names = {_t(c.child_by_field_name("function")).split(".")[-1] for c in _walk(handler) if c.type == "call_expression"}
    for d in _walk(m.tree.root_node):
        if d.type in ("method_definition", "function_declaration") and d.child_by_field_name("name") is not None \
                and _t(d.child_by_field_name("name")) in names and REPAIR.search(_t(d)):
            return True
    return any(nm in m.funcs and REPAIR.search(_t(m.funcs[nm])) for nm in names)


def ts_sites(root: Path, files: list[str], max_callers: int = 50) -> list[dict]:
    files = [f for f in files if not f.endswith(".d.ts") and ".min." not in f]
    repo = Repo(root, files)
    texts = {}
    for rel in files:
        src = read_text(root / rel)
        if src and not vendored(rel, src):
            texts[rel] = src
    out, wrappers, factory, seeds = [], [], [], []
    for rel, src in texts.items():
        if not TRIGGER.search(src):
            continue
        m = repo.mod(rel)
        _DECLS.clear()      # node ids are per tree
        if m is None:
            continue
        for call in _walk(m.tree.root_node):
            if call.type != "call_expression":
                continue
            try:
                api, how, obj = _api(m, call)
                lc = None
                if not api:
                    f = call.child_by_field_name("function")
                    if f is not None and f.type == "identifier" and LC_AGENT.match(_t(f)) and LC_PKG.match(m.imports.get(_t(f), ("", ""))[0]) \
                            and not _run_here(call):
                        # a prebuilt agent made here and handed back: its runs happen where it is handed, the model's
                        # requests are this agent's (`return createReactAgent({llm: model, tools, prompt})`)
                        lc = _lc_value(Render(m, _fn_of(call), call.start_byte), call, 0)
                        if lc is None:
                            continue
                        how, obj = "langchain", None
                    elif f is None or f.type != "member_expression" or _t(f.child_by_field_name("property")) not in LC_RUN:
                        continue
                    else:
                        lr = Render(m, _fn_of(call), call.start_byte)
                        lc = _lc_model(lr, f.child_by_field_name("object"))
                    if lc is None:
                        continue
                    how, obj = "langchain", None
                fn = _fn_of(call)
                r = Render(m, fn, call.start_byte)
                if lc is not None:
                    api, req = _lc_request(r, call, lc)
                else:
                    req = _request(r, call, api, how, obj)
                site = _site(m, fn, call, api, how, req)
                site["params_used"] = sorted(r.used)
                if _json_unasked(req["msgs"], site["usage"], m, fn, call):
                    site["usage"]["json"] = None    # a JSON parse tried first on a reply asked for in another format
                if api == "embeddings":     # no text reply: set aside from the reply rules, read by the loop and timeout rules
                    site.update(output="media", embedding=True)
                out.append(site)
                seeds.append((m, fn, call, site))
                if not site["model"] and obj is not None:
                    factory.append((site, m, fn, obj))
                follow = {u for u in r.used if any(p.kind == P.VAR and p.text.split(".")[0].split("[")[0] == u
                                                   for msg in req["msgs"] if msg.head or msg.role == "history" for p in msg.parts)}
                follow |= getattr(r, "knobs", set())
                if fn is not None and follow and _fn_name(fn):
                    wrappers.append((m, fn, call, api, how, obj, site))
            except RecursionError:
                continue
    for s, m, fn, obj in factory:
        s["model"] = _factory_model(repo, texts, m, fn, obj) or s["model"]
        s["provider"] = "anthropic" if "claude" in s["model"] else s["provider"]
    for _ in range(3):      # a caller that hands its parameters on to a wrapper: its callers too (two or three hops)
        relays: list = []
        out += _callers_all(repo, texts, wrappers, max_callers, relays)
        wrappers = relays
        if not wrappers:
            break
    seeds += [(*s["_node"], s) for s in out if s.get("_node") and s.get("via")]
    try:
        _far(repo, texts, seeds)
    except RecursionError:
        pass
    for s in out:
        s.pop("_node", None)
    made = {(s["file"], s["line"]): s["model"] for s, *_ in factory if s["model"]}
    for s in out:       # a caller of a wrapper whose model the factory that made it was given
        if not s["model"] and s.get("via") and (s["via"]["file"], s["via"]["line"]) in made:
            s["model"] = made[(s["via"]["file"], s["via"]["line"])]
            s["provider"] = "anthropic" if "claude" in s["model"] else s["provider"]
    if out:
        out += _system_sites_all(repo, texts, {(s["file"], s["symbol"]) for s in out if s.get("api") != "prompt" and
                                               (not s.get("via") or any(msg.head and any(p.kind == P.LIT for p in msg.parts)
                                                                        for msg in s.get("_msgs") or []))})
    return out


def _lc_class(m: Mod, name: str, depth: int = 0) -> bool:
    """A LangChain.js chat model class: imported from a langchain package, or taken from one with a dynamic import
    (`const { ChatAnthropic } = await import("@langchain/anthropic")`); a class of the repository that extends one counts
    too (in the file, or imported from another file of the repository: `class Counting extends ChatOpenAI`)."""
    if not name or depth > 3:
        return False
    got = m.imports.get(name)
    if got and LC_PKG.match(got[0]):
        return name.startswith("Chat") or "Chat" in name
    if name.startswith("Chat") and re.search(rf"\{{[^}}]*\b{re.escape(name)}\b[^}}]*\}}\s*=\s*(?:await\s+)?(?:import|require)\(\s*['\"](?:@langchain/|langchain/)", m.src):
        return True
    sup = re.search(rf"\bclass\s+{re.escape(name)}\s+extends\s+([A-Za-z_$][\w$]*)", m.src)
    if sup:
        return sup.group(1) != name and _lc_class(m, sup.group(1), depth + 1)
    imp = m.imported(name) if got else None
    other = m.repo.mod(imp[0]) if imp and imp[1] not in ("*", "default") else None
    return other is not None and other is not m and _lc_class(other, imp[1], depth + 1)


def _lc_ctors(m: Mod, fn, depth: int = 0) -> list:
    """(module, `new Chat..(..)` node) of the chat models a factory function builds, or returns from a factory it calls."""
    if fn is None or depth > 2:
        return []
    out = []
    for n in _walk(fn):
        if n.type == "new_expression" and _lc_class(m, _t(n.child_by_field_name("constructor"))):
            out.append((m, n))
    if out:
        return out
    for n in _walk(fn):
        if n.type == "return_statement" and n.named_children:
            v = _unwrap(n.named_children[0])
            v = _unwrap(v.named_children[0]) if v is not None and v.type == "await_expression" and v.named_children else v
            if v is not None and v.type == "call_expression":
                got = _fn_def(m, v.child_by_field_name("function"))
                if got is not None:
                    out += _lc_ctors(got[0], got[1], depth + 1)
    return out


def _fn_def(m: Mod, f):
    """(module, function node) of a call's function when the repository writes it: the file's own, or imported."""
    if f is None or f.type != "identifier":
        return None
    name = _t(f)
    if name in m.funcs:
        return m, m.funcs[name]
    got = m.imported(name)
    other = m.repo.mod(got[0]) if got and got[1] not in ("*", "default") else None
    return (other, other.funcs[got[1]]) if other is not None and got[1] in other.funcs else None


LC_BIND = ("bindTools", "bind", "withConfig", "withRetry", "withFallbacks", "withStructuredOutput")


def _nested_fn(m: Mod, outer, name: str):
    """A function named `name` declared inside `outer` (`const useModel = () => { const getModel = () => ..; return
    {getModel} }`): what `useModel().getModel()` runs."""
    for n in _walk(outer):
        if n.type == "variable_declarator" and _t(n.child_by_field_name("name")) == name:
            v = _unwrap(n.child_by_field_name("value"))
            if v is not None and v.type in FN_TYPES:
                return v
        elif n.type in ("method_definition", "function_declaration") and n.child_by_field_name("name") is not None and \
                _t(n.child_by_field_name("name")) == name and n != outer:
            return n
    return None


def _made_by(m: Mod, made, name: str):
    """(module, function) a value made by `made` (a call of a function of the repository) holds under `name`."""
    if made is None or made.type != "call_expression":
        return None
    d = _fn_def(m, made.child_by_field_name("function"))
    if d is None:
        return None
    nf = _nested_fn(d[0], d[1], name) if d[1] is not None else None
    return (d[0], nf) if nf is not None else None


def _lc_writes(r: Render, name: str) -> list:
    """The writes of `name` before the call, in its function or else in a function around it (a closure's model)."""
    ws = r._writes(name)
    if ws or r.fn is None:
        return ws
    for a in _ancestors(r.fn):
        if a.type in FN_TYPES:
            got = [w for w in _write_index(r.m, a).get(name, ()) if w[1].start_byte < r.fn.start_byte]
            if got:
                return got
    return []


def _lc_model(r: Render, recv, depth: int = 0):
    """(ctors, options objects the caller hands the factory as (Render, node), agent) of a LangChain chat model held in
    `recv`; None when it holds none. Also through a model bound to tools or options (`model.bindTools(t)`), piped after a
    prompt (`prompt.pipe(model)`), or made by a function a hook returns (`useModels().getModel()`)."""
    u = _unwrap(recv)
    if u is None or depth > 3:
        return None
    if u.type == "await_expression" and u.named_children:
        u = _unwrap(u.named_children[0])
    if u is not None and u.type in ("call_expression", "new_expression"):
        return _lc_value(r, u, depth)
    if u is None or u.type != "identifier":
        return None
    sets = [w for w in _lc_writes(r, _t(u)) if w[0] == "set"]
    if len(sets) != 1:
        return None
    return _lc_value(r, sets[0][2], depth)


def _lc_value(r: Render, v, depth: int):
    v = _unwrap(v)
    v = _unwrap(v.named_children[0]) if v is not None and v.type == "await_expression" and v.named_children else v
    if v is not None and v.type == "binary_expression" and _t(v.child_by_field_name("operator")) == "&&":
        v = _unwrap(v.child_by_field_name("right"))      # `model && createReactAgent({llm: model})`
    if v is None:
        return None
    if v.type == "new_expression" and _lc_class(r.m, _t(v.child_by_field_name("constructor"))):
        return [(r.m, v)], [], False
    if v.type != "call_expression":
        return None
    f = _unwrap(v.child_by_field_name("function"))
    an = v.child_by_field_name("arguments")
    args = an.named_children if an is not None else []
    if f is not None and f.type == "member_expression":
        prop, obj = _t(f.child_by_field_name("property")), f.child_by_field_name("object")
        if prop == "pipe":      # `prompt.pipe(model)`: the model is piped after the prompt; `model.pipe(parser)` runs it first
            got = _lc_model(r, args[0], depth + 1) if args else None
            return got or _lc_model(r, obj, depth + 1)
        if prop in LC_BIND:
            return _lc_model(r, obj, depth + 1)
        ou = _unwrap(obj)
        d = _made_by(r.m, ou, prop) if ou is not None and ou.type == "call_expression" else None
        if d is not None:
            ctors = _lc_ctors(d[0], d[1])
            return (ctors, [], False) if ctors else None
        return None
    if f is not None and LC_AGENT.match(_t(f)) and args:
        fl = _obj_fields(r, args[0])
        held = fl.get("llm") or fl.get("model")
        got = _lc_model(r, held, depth + 1) if held is not None else None
        return (got[0], got[1], True) if got else None
    d = _fn_def(r.m, f)
    if d is None and f is not None and f.type == "identifier":      # `const { getModel } = useModels()`
        fw = [w for w in _lc_writes(r, _t(f)) if w[0] == "field:" + _t(f)]
        d = _made_by(r.m, _unwrap(fw[0][2]), _t(f)) if len(fw) == 1 else None
    if d is None:
        return None
    ctors = _lc_ctors(d[0], d[1])
    if not ctors:
        return None
    return ctors, [(r, a) for a in args if _unwrap(a) is not None and _unwrap(a).type == "object"], False


def _run_here(call) -> bool:
    """The agent a call makes is run in the same function (`const agent = createReactAgent(..); agent.invoke(..)`): that
    run is the site."""
    d = next((a for a in _ancestors(call) if a.type in ("variable_declarator", "statement_block") + FN_TYPES), None)
    if d is None or d.type != "variable_declarator":
        return False
    nm, fn = _t(d.child_by_field_name("name")), _fn_of(call)
    body = _t(fn) if fn is not None else ""
    return bool(nm) and bool(re.search(rf"\b{re.escape(nm)}\s*\.\s*(?:{'|'.join(LC_RUN)})\s*\(", body))


def _lc_request(r: Render, call, got) -> tuple[str, dict]:
    """(api, request) of a run of a LangChain.js chat model: the model class's options where it is built (one class, or
    several a factory picks from at run time), the limit and streaming the factory's caller asks for, the messages run."""
    ctors, opts, agent = got
    classes = {_t(n.child_by_field_name("constructor")) for _, n in ctors}
    apis = {LC_API.get(c, "anthropic" if "Anthropic" in c else "gemini" if "Google" in c else "openai_chat") for c in classes}
    api = apis.pop() if len(apis) == 1 else "openai_chat"
    cm, cn = ctors[0]
    an = cn.child_by_field_name("arguments")
    obj = an.named_children[0] if an is not None and an.named_children else None
    cr = Render(cm, _fn_of(cn), cn.start_byte)
    req = _request(cr, call, api, "langchain", obj) if obj is not None and len(ctors) == 1 else \
        _request(cr, call, api, "langchain", None)
    if len(ctors) > 1:
        req["model"] = ""
    for orr, o in opts:
        fl = _obj_fields(orr, o)
        ck = next((k for k in CAP_KEYS if k in fl), "")
        if ck:
            req.update(cap=_cap(orr, fl[ck]), cap_key=ck, cap_given=True)
        if "streaming" in fl:
            req["stream"] = _t(fl["streaming"]) == "true"
    if "streaming" in (_obj_fields(cr, obj) if obj is not None and len(ctors) == 1 else {}) and not opts:
        req["stream"] = _t(_obj_fields(cr, obj)["streaming"]) == "true"
    fname = _t(call.child_by_field_name("function"))
    if re.search(r"\.(stream|streamEvents)$", fname):
        req["stream"] = True
    cargs = call.child_by_field_name("arguments")
    a0 = cargs.named_children[0] if cargs is not None and cargs.named_children else None
    msgs: list[P.Message] = [m for m in req["msgs"] if m.role == "tools"]
    if LC_AGENT.match(fname) and a0 is not None:     # the agent's own request: its prompt, then the turns it is run with
        fl = _obj_fields(r, a0)
        sp = next((fl[k] for k in ("prompt", "stateModifier", "messageModifier", "systemPrompt") if k in fl), None)
        if "tools" in fl:
            msgs.append(P.Message("tools", r.text(fl["tools"])))
        if sp is not None:
            msgs.append(P.Message("system", r.text(sp)))
        msgs.append(P.Message("history", P.unk("agent turns", "")))
        req["msgs"] = msgs
        return api, req
    if a0 is not None:
        u = _unwrap(a0)
        if agent and u is not None and u.type == "object" and "messages" in _pairs(u):
            msgs += r.messages(_pairs(u)["messages"])
        else:
            msgs += r.messages(a0)
    req["msgs"] = msgs
    return api, req


def _factory_model(repo: Repo, texts: dict, m: Mod, fn, obj) -> str:
    """The model of a request sent from a closure, when the model is a parameter of the function that made the closure
    (`function makeModel(key, model) { return async (q) => client.messages.create({model, ...}) }`): the static model its
    callers pass (an env value with a default reads as the default); '' when they pass none or differ."""
    fields = _obj_fields(Render(m, fn, 1 << 60), obj) if _unwrap(obj) is not None and _unwrap(obj).type == "object" else {}
    mu = _unwrap(fields.get("model"))
    if mu is None or mu.type not in ("identifier", "shorthand_property_identifier"):
        return ""
    name, field = _t(mu), ""
    outer = next((a for a in _ancestors(fn) if a.type in FN_TYPES and name in _params(a)), None) if fn is not None else None
    if outer is None and fn is not None:        # `const { model } = options` in the factory, options its parameter
        for a in _ancestors(fn):
            if a.type not in FN_TYPES:
                continue
            ws = [w for w in _write_index(m, a).get(name, ()) if w[0].startswith("field:")]
            if len(ws) == 1 and _unwrap(ws[0][2]) is not None and _t(_unwrap(ws[0][2])) in _params(a):
                outer, field, name = a, ws[0][0][6:], _t(_unwrap(ws[0][2]))
                break
    if outer is None or not _fn_name(outer):
        return ""
    ps = outer.child_by_field_name("parameters")
    idx = next((i for i, p in enumerate(ps.named_children if ps is not None else []) if name in {_t(x) for x in _walk(p) if x.type == "identifier"}), None)
    if idx is None:
        return ""
    fname, got = _fn_name(outer), set()
    for rel, src in texts.items():
        if fname not in src or re.search(r"(^|/)(tests?|__tests__)/|\.(test|spec)\.", rel):
            continue        # a test passes a stand-in model
        cm = repo.mod(rel)
        if cm is None or not (cm is m or (cm.imported(fname) or ("", ""))[0] == m.rel):
            continue
        for call in _walk(cm.tree.root_node):
            if call.type != "call_expression" or _t(call.child_by_field_name("function")) != fname:
                continue
            an = call.child_by_field_name("arguments")
            args = an.named_children if an is not None else []
            if idx >= len(args):
                continue
            r = Render(cm, _fn_of(call), call.start_byte)
            a = _unwrap(args[idx])
            if a is not None and a.type == "identifier":
                sets = [w for w in r._writes(_t(a)) if w[0] == "set"]
                a = _unwrap(sets[-1][2]) if len(sets) == 1 else a
            if field:
                a = _pairs(a).get(field) if a is not None and a.type == "object" else None
                a = _unwrap(a) if a is not None and a.type != "shorthand_property_identifier" else a
            if a is not None and a.type == "binary_expression" and _t(a.child_by_field_name("operator")) in ("||", "??"):
                a = a.child_by_field_name("right")      # `process.env.M || "x"`: the code's default stands for it
            _DEFAULTS[0] = True
            try:
                parts = r.text(a) if a is not None else []
            finally:
                _DEFAULTS[0] = False
            got.add(P.text_of(parts) if P.static(parts) else "")
    return got.pop() if len(got) == 1 else ""


def _site(m: Mod, fn, call, api: str, how: str, req: dict, via: dict | None = None, at=None) -> dict:
    node = at or call
    line = node.start_point[0] + 1
    lines = m.src.splitlines()
    code = (lines[line - 1] if line - 1 < len(lines) else "").strip()[:200]
    provider = req.get("provider") or ("anthropic" if api == "anthropic" or "claude" in (req.get("model") or "") else "google" if api == "gemini" else "openai-compatible")
    return {"file": m.rel, "line": line, "end_line": node.end_point[0] + 1, "language": "typescript", "runtime": "node", "symbol": _symbol(fn),
            "function": _fn_name(fn), "text": f"{code}|{via.get('file') if via else ''}", "code": code, "api": api, "provider": provider, "how": how,
            "model": req["model"], "cap": req["cap"], **({"cap_low": req["cap_low"]} if req.get("cap_low") is not None else {}), "cap_key": req["cap_key"], "cap_given": req["cap_given"], "structured": req["structured"],
            "stream": req["stream"], "thinking": req["thinking"], "thinking_off": req.get("thinking_off", False), "cache_control": req["cache_control"],
            "usage": _usage(m, fn, call) if via is None else (via.get("usage") or {}), "parts": P.describe(req["msgs"]), "_msgs": req["msgs"],
            "_schema": req.get("schema"),
            **({"via": {k: v for k, v in via.items() if k != "usage"}} if via else {})}


def _same(a, b) -> bool:
    return a is b or (a is not None and b is not None and (a.start_byte, a.end_byte, a.type) == (b.start_byte, b.end_byte, b.type))


def _type_names(m: Mod, ann) -> set:
    """The declarations (file, name) of the types an annotation names (`Llm`, `Promise<Llm>`, `Llm | null`)."""
    out = set()
    for x in (_walk(ann) if ann is not None else []):
        if x.type == "type_identifier":
            nm = _t(x)
            got = (m.rel, nm) if nm in m.decls() else m.imported(nm)
            if got:
                out.add(got)
    return out


def _owner_types(repo: Repo, m: Mod, fn) -> set:
    """The types a method's object is declared as: a class's own name and the interfaces it implements, or the declared
    return type of the function that returns the object literal holding the method (a factory: `function x(): Llm`)."""
    if fn is None or not (fn.type == "method_definition" or (fn.parent is not None and fn.parent.type == "pair")):
        return set()
    for a in _ancestors(fn):
        if a.type in ("class_declaration", "class", "abstract_class_declaration"):
            out = {(m.rel, _t(a.child_by_field_name("name")))} if a.child_by_field_name("name") is not None else set()
            for h in a.named_children:
                if h.type == "class_heritage":
                    out |= _type_names(m, h)
            return out
        if a.type in FN_TYPES:
            return _type_names(m, a.child_by_field_name("return_type"))
    return set()


def _instance_types(m: Mod, fn, obj, depth: int = 0) -> set:
    """The class (file, name) a module-level instance is made with: `export const queue = new Queue()` in this file, or
    imported from another (also with `const { queue } = await import("./queue")` in the function)."""
    u = _unwrap(obj)
    if u is None or u.type != "identifier" or depth > 3:
        return set()
    name, om, oname = _t(u), None, ""
    if name in m.consts:
        om, oname = m, name
    else:
        imp = m.imported(name)
        if imp and imp[1] not in ("*", "default"):
            om, oname = m.repo.mod(imp[0]), imp[1]
        for a in [x for x in _ancestors(u) if x.type in FN_TYPES][:3] if om is None else []:
            for d in _walk(a):
                if d.type == "variable_declarator" and d.child_by_field_name("name") is not None and \
                        d.child_by_field_name("name").type == "object_pattern" and \
                        name in {_t(c) for c in d.child_by_field_name("name").named_children}:
                    mm = re.search(r"\bimport\(\s*['\"`]([^'\"`]+)['\"`]", _t(d.child_by_field_name("value") or d))
                    f = m.repo.resolve(m.rel, mm.group(1)) if mm else ""
                    om, oname = (m.repo.mod(f) if f else None), name
                    break
            if om is not None:
                break
    if om is None or oname not in om.consts:
        return set()
    v = _unwrap(om.consts[oname])
    if v is not None and v.type == "new_expression":
        c = v.child_by_field_name("constructor")
        cn = _t(c) if c is not None and c.type == "identifier" else ""
        got = (om.rel, cn) if cn and cn in om.decls() else om.imported(cn) if cn else None
        return {got} if got else set()
    return set()


def _method_types(m: Mod, cls: tuple, meth: str) -> set:
    """The declared return types of a class's method (`current(): Provider`)."""
    cm = m.repo.mod(cls[0])
    d = cm.decls().get(cls[1]) if cm is not None else None
    for n in (_walk(d) if d is not None else []):
        if n.type == "method_definition" and _t(n.child_by_field_name("name")) == meth:
            return _type_names(cm, n.child_by_field_name("return_type"))
    return set()


def _receiver_types(m: Mod, fn, obj) -> set:
    """The declared types of a call's receiver: a parameter or local annotated with a type, a local set from a function
    of the repository with a declared return type, or a class field (`this.llm`)."""
    if obj is None:
        return set()
    if obj.type == "member_expression" and _t(obj.child_by_field_name("object")) == "this":
        prop = _t(obj.child_by_field_name("property"))
        cls = next((a for a in _ancestors(obj) if a.type in ("class_declaration", "class", "abstract_class_declaration")), None)
        for n in (_walk(cls) if cls is not None else []):
            if n.type == "public_field_definition" and _t(n.child_by_field_name("name")) == prop or \
                    n.type == "required_parameter" and any(c.type == "accessibility_modifier" for c in n.named_children) and \
                    _t(n.child_by_field_name("pattern")) == prop:
                return _type_names(m, n.child_by_field_name("type"))
        return set()
    if obj.type == "member_expression":     # `ctx.llm` with `ctx: Context`, `interface Context { llm: Llm }`
        prop = _t(obj.child_by_field_name("property"))
        out = set()
        for rel, tname in _receiver_types(m, fn, _unwrap(obj.child_by_field_name("object"))):
            dm = m.repo.mod(rel)
            d = dm.decls().get(tname) if dm is not None else None
            for n in (_walk(d) if d is not None else []):
                if n.type in ("property_signature", "public_field_definition") and _t(n.child_by_field_name("name")) == prop:
                    ann = n.child_by_field_name("type")
                    out |= _type_names(dm, ann)
                    break
        return out
    if obj.type != "identifier":
        return set()
    name = _t(obj)
    scope = fn
    while True:
        for n in (_walk(scope) if scope is not None else m.tree.root_node.named_children):
            if n.type in ("required_parameter", "optional_parameter") and _t(n.child_by_field_name("pattern")) == name and \
                    _same(_fn_of(n), scope) or n.type == "variable_declarator" and _t(n.child_by_field_name("name")) == name and _same(_fn_of(n), scope):
                got = _type_names(m, n.child_by_field_name("type"))
                v = _unwrap(n.child_by_field_name("value"))
                if not got and v is not None and v.type == "await_expression" and v.named_children:
                    v = _unwrap(v.named_children[0])
                if not got and v is not None and v.type == "call_expression":
                    cf = _unwrap(v.child_by_field_name("function"))
                    target = None
                    if cf is not None and cf.type == "identifier":
                        if _t(cf) in m.funcs:
                            target = (m, m.funcs[_t(cf)])
                        else:
                            imp = m.imported(_t(cf))
                            om = m.repo.mod(imp[0]) if imp else None
                            target = (om, om.funcs[imp[1]]) if om is not None and imp[1] in om.funcs else None
                    if target is not None:
                        got = _type_names(target[0], target[1].child_by_field_name("return_type"))
                    elif cf is not None and cf.type == "member_expression":    # `registry.active()` on a module's instance
                        for cls in _instance_types(m, scope, cf.child_by_field_name("object")):
                            got |= _method_types(m, cls, _t(cf.child_by_field_name("property")))
                if got:
                    return got
        if scope is None:
            return set()
        scope = _fn_of(scope)


def _bind(cr: Render, call, wfn, wsite: dict) -> dict:
    """The wrapper's parameters as the call passes them, read in the caller's context (`cr`)."""
    ps = wfn.child_by_field_name("parameters") or wfn.child_by_field_name("parameter")
    pnames = []
    for p in (ps.named_children if ps is not None and ps.type == "formal_parameters" else [ps] if ps is not None else []):
        pat = p.child_by_field_name("pattern") if p.type in ("required_parameter", "optional_parameter") else p
        pnames.append(pat)
    an = call.child_by_field_name("arguments")
    args = an.named_children if an is not None else []
    bind = {}
    for pat, a in zip(pnames, args):
        if pat is None:
            continue
        if pat.type == "identifier":
            bind[_t(pat)] = [p for msg in cr.messages(a) for p in msg.parts] if _t(pat) in wsite["params_used"] and \
                "messages" in _t(pat).lower() else cr.text(a)
            ua = _unwrap(a)
            if ua is not None and ua.type == "identifier":
                for k, v in cr.bind.items():        # an object handed on from the caller's caller, field by field
                    if k.startswith(_t(ua) + "."):
                        bind[_t(pat) + k[len(_t(ua)):]] = v
                sets = [w for w in cr._writes(_t(ua)) if w[0] == "set"]     # `const req = {...}; complete(req)`
                ua = _unwrap(sets[-1][2]) if len(sets) == 1 else None
            if ua is not None and ua.type == "object":      # `complete({system, prompt, maxTokens: 50})` read as `req.system`
                for k, v in _pairs(ua).items():
                    _DEFAULTS[0] = k == "model"
                    try:
                        bind[f"{_t(pat)}.{k}"] = cr.text(v)
                    finally:
                        _DEFAULTS[0] = False
                open_ = False
                for c in ua.named_children:     # `{...o, onText}`: the fields of an object the caller was handed
                    x = _unwrap(c.named_children[0]) if c.type == "spread_element" and c.named_children else None
                    if c.type != "spread_element":
                        continue
                    if x is None or x.type != "identifier" or f"{_t(x)}.*" not in cr.bind:
                        open_ = True
                        continue
                    for k, v in cr.bind.items():
                        if k.startswith(_t(x) + ".") and f"{_t(pat)}{k[len(_t(x)):]}" not in bind:
                            bind[f"{_t(pat)}{k[len(_t(x)):]}"] = v
                if not open_:
                    bind[f"{_t(pat)}.*"] = P.lit("undefined")     # a field the caller does not pass
        elif pat.type == "object_pattern" and _unwrap(a) is not None and _unwrap(a).type == "object":
            d = _pairs(_unwrap(a))
            for k in _walk(pat):
                if k.type == "shorthand_property_identifier_pattern" and _t(k) in d:
                    bind[_t(k)] = cr.text(d[_t(k)])
    return bind


def _bind_msgs(cr: Render, call, wfn, wsite: dict) -> dict:
    """The message lists the call hands to the wrapper's parameters, read in the caller's context with their roles (a
    system message the caller writes stays the head of the request)."""
    ps = wfn.child_by_field_name("parameters") or wfn.child_by_field_name("parameter")
    pnames = [p.child_by_field_name("pattern") if p.type in ("required_parameter", "optional_parameter") else p
              for p in (ps.named_children if ps is not None and ps.type == "formal_parameters" else [ps] if ps is not None else [])]
    an = call.child_by_field_name("arguments")
    out = {}
    for pat, a in zip(pnames, an.named_children if an is not None else []):
        if pat is None or pat.type != "identifier" or _t(pat) not in wsite["params_used"]:
            continue
        ua = _unwrap(a)
        if ua is None or ua.type not in ("array", "identifier"):
            continue
        got = cr.messages(a)
        if any(msg.role != "history" for msg in got):
            out[_t(pat)] = got
    return out


def _through(cr: Render, call, w):
    """The request a call of a wrapper sends: its arguments bound to the wrapper's parameters, hop by hop down to the
    call that sends it. (request, the wrapper that sends it)."""
    wm, wfn, wcall, api, how, obj, wsite = w
    r = Render(wm, wfn, wcall.start_byte, _bind(cr, call, wfn, wsite))
    r.bind_msgs = _bind_msgs(cr, call, wfn, wsite)
    if wsite.get("_next") is not None:
        return _through(r, wcall, wsite["_next"])
    return _request(r, wcall, api, how, obj), w


def _callers(repo: Repo, texts: dict, wrappers: list, max_callers: int, relays: list | None = None) -> list[dict]:
    """Each call of a wrapper is a site. A caller that hands its own parameters on (`ask(req)` calling
    `provider.complete({system: req.system})`) is also a wrapper of the next round (`relays`): its callers are sites too."""
    if not wrappers:
        return []
    names = {_fn_name(w[1]) for w in wrappers}
    out, count = [], {}
    for rel, src in texts.items():
        if not any(n in src for n in names):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for call in _walk(m.tree.root_node):
            if call.type != "call_expression":
                continue
            f = _unwrap(call.child_by_field_name("function"))
            member = f is not None and f.type == "member_expression"
            called = _t(f.child_by_field_name("property")) if member else _t(f) if f is not None and f.type == "identifier" else ""
            if called not in names:
                continue
            for w in wrappers:
                wm, wfn, wcall, api, how, obj, wsite = w
                nm = _fn_name(wfn)
                if nm != called or count.get(id(wfn), 0) >= max_callers or _fn_of(call) == wfn:
                    continue
                if member:      # `llm.complete(...)`: the receiver is declared as a type the wrapper's object is
                    tied = bool(_owner_types(repo, wm, wfn) & _receiver_types(m, _fn_of(call), _unwrap(f.child_by_field_name("object"))))
                else:
                    tied = (m is wm and wm.funcs.get(nm) == wfn) or (m.imported(nm) or ("", ""))[0] == wm.rel
                if not tied:
                    continue
                fn = _fn_of(call)
                cr = Render(m, fn, call.start_byte)
                try:
                    req, sender = _through(cr, call, w)
                except RecursionError:
                    continue
                wu = wsite.get("usage") or {}
                use = _usage(m, fn, call, caller=True) if wu.get("returns_reply") or not wu.get("text_used") else wu
                use = P.from_wrapper(use, wu)      # a check or a parse in the wrapper is the caller's too
                sm, _sfn, scall = sender[0], sender[1], sender[2]
                via = {"file": sm.rel, "line": scall.start_point[0] + 1, "function": _fn_name(sender[1]), "usage": use}
                site = _site(m, fn, scall, api, how, req, via=via, at=call)
                site.update(file=m.rel, symbol=_symbol(fn), function=_fn_name(fn), params_used=sorted(cr.used), _node=(m, fn, call))
                out.append(site)
                count[id(wfn)] = count.get(id(wfn), 0) + 1
                open_ = {u for u in cr.used if any(p.kind == P.VAR and p.text.split(".")[0].split("[")[0] == u
                                                   for msg in req["msgs"] if msg.head for p in msg.parts)}
                if relays is not None and open_ and _fn_name(fn) and not re.search(r"(^|/)(tests?|__tests__)/|\.(test|spec)\.", m.rel):
                    relays.append((m, fn, call, api, how, obj, {"params_used": sorted(cr.used), "usage": use, "_next": w}))
    return out


def _system_sites(repo: Repo, texts: dict, taken: set) -> list[dict]:
    out, seen = [], set()
    for rel, src in texts.items():
        if not re.search(r"system|instructions", src, re.I):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for n in _walk(m.tree.root_node):
            expr, how = None, ""
            if n.type == "pair" and SYSTEM_KEY.match(_t(n.child_by_field_name("key"))):
                expr, how = n.child_by_field_name("value"), f"{_t(n.child_by_field_name('key')).strip(chr(39) + chr(34))}:"
                v = _unwrap(expr)
                sib = _pairs(n.parent) if n.parent is not None and n.parent.type == "object" else {}
                if v is not None and v.type == "string" and len(_unquote(_t(v))) < LABEL_CHARS and \
                        (not set(sib) & REQUEST_KEYS or all(_short_label(x) for x in sib.values())):
                    continue        # `{system: "System", model: "Assistant"}`: a label of a UI map, not a request
            elif n.type == "object":
                d = _pairs(n)
                role = d.get("role")
                if role is not None and role.type == "string" and _unquote(_t(role)) in ("system", "developer") and "content" in d:
                    expr, how = d["content"], f"role {_unquote(_t(role))}"
            elif n.type == "variable_declarator" and SYSTEM_NAME.match(_t(n.child_by_field_name("name"))) and n.child_by_field_name("value") is not None:
                expr, how = n.child_by_field_name("value"), _t(n.child_by_field_name("name"))
            if expr is None:
                continue
            fn = _fn_of(n)
            if fn is not None and (rel, _symbol(fn)) in taken:
                continue
            u = _unwrap(expr)
            if u is None or u.type in ("identifier",) and fn is not None and Render(m, fn, n.start_byte)._writes(_t(u)):
                continue
            if u.type in ("arrow_function", "function_expression", "object", "true", "false", "null", "undefined"):
                continue
            try:
                r = Render(m, fn, n.start_byte)
                parts = r.text(expr)
            except RecursionError:
                continue
            if not any(p.kind == P.LIT and p.text.strip() for p in parts):
                continue
            sig = (rel, _symbol(fn), tuple((p.kind, len(p.text)) for p in parts))
            if sig in seen:
                continue
            seen.add(sig)
            req = {"msgs": [P.Message("system", parts)], "model": "", "cap": None, "cap_key": "", "cap_given": False, "structured": [],
                   "stream": False, "thinking": [], "cache_control": "cache_control" in (_t(fn) if fn is not None else "") or "cacheControl" in (_t(fn) if fn is not None else "")}
            site = _site(m, fn, n, "prompt", how, req)
            site["usage"] = {}
            out.append(site)
    return out


__all__ = ["ts_sites", "json"]


def _guard(f):
    """A pass over files that skips a file whose expressions nest deeper than the reader can follow (RecursionError)."""
    def run(repo, texts, *a, **k):
        out = []
        for rel in list(texts):
            try:
                out += f(repo, {rel: texts[rel]}, *a, **k)
            except RecursionError:
                continue
        return out
    return run


_callers_all = _guard(_callers)
_system_sites_all = _guard(_system_sites)


# --- a reply handed back further than the hops: replyflow -----------------------------------------------------------

NOT_VALUE = re.compile(r"^(JSON\.stringify|String|console\.\w+|logger\.\w+)\s*\(|^new\s+\w*Error\b|\.length$")
PARSES = re.compile(r"JSON5?\.parse\(|parseJSON\(|jsonrepair\(|parsePartialJson\(")
PARSE_NAME = re.compile(r"(?i)json|parse|extract|decode")
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|__mocks__)/|\.(test|spec)\.")


def _far(repo: Repo, texts: dict, seeds: list) -> None:
    """Parses of a reply's text in functions that get it back through any number of calls (replyflow.follow), put on the
    request sites they read as `far_json` (as go_extract._far). A call is tied to a function as the hops tie it, by
    `this.name(...)` in the same class, or by the class a value was made with (`const a = new Agent(); a.run()`)."""
    fns, sd = {}, {}
    callee_of, resolvers = {}, set()
    for i, (m, fn, call, site) in enumerate(seeds):
        for _ in range(3):      # a send in a closure handed to a helper that returns what it returns (`await withRetry(() =>
            # send())`, `queue.add(() => fetch(..))`, `limit(() => ..)`): the helper's call carries the reply
            if fn is None or fn.type not in ("arrow_function", "function_expression", "function") or fn.parent is None or \
                    fn.parent.type != "arguments" or fn.parent.parent is None or fn.parent.parent.type != "call_expression":
                break
            if not (site["usage"].get("returns_reply") and call is seeds[i][2] or _reply_names(m, fn, call)[1]):
                break
            call, fn = fn.parent.parent, _fn_of(fn.parent.parent)
        if fn is None or not _fn_name(fn) or TEST_PATH.search(m.rel):
            continue
        if site.get("via") or not (call is seeds[i][2] and site["usage"].get("returns_reply") or _reply_names(m, fn, call)[1]):
            # a wrapper's caller is a seed only as a queue's relay (the wrapper's own send is followed from its site)
            names = _reply_names(m, fn, call)[0] if site.get("via") else {}
            if not (names and _resolves(fn, names)):
                continue
            # a wrapper's caller that hands the reply to a queued promise: followed to the queue's entry named as the
            # method it calls (`queue.generate` for `provider.generate`), one key per method
            sf = _unwrap(seeds[i][2].child_by_field_name("function"))
            k = (m.rel, fn.start_byte, _t(sf.child_by_field_name("property")) if sf is not None and sf.type == "member_expression" else "")
            resolvers.add(k)
            fns[k] = (m, fn)
            sd.setdefault(k, set()).add(i)
            continue
        k = (m.rel, fn.start_byte)
        fns[k] = (m, fn)
        sd.setdefault(k, set()).add(i)
    if not sd:
        return
    calls_of, nodes, memo = {}, {}, {}

    def calls_in(m):
        if m.rel not in calls_of:
            out = []
            for c in _walk(m.tree.root_node):
                if c.type != "call_expression":
                    continue
                f = _unwrap(c.child_by_field_name("function"))
                member = f is not None and f.type == "member_expression"
                out.append((_t(f.child_by_field_name("property")) if member else _t(f) if f is not None and f.type == "identifier" else "", c))
            calls_of[m.rel] = out
        return calls_of[m.rel]

    def callers(k):
        m0, f0 = fns[k]
        name = _fn_name(f0)
        out = []
        for rel, src in texts.items() if name else []:
            if name not in src:
                continue
            m = repo.mod(rel)
            if m is None:
                continue
            for nm, call in calls_in(m):
                if nm != name:
                    continue
                fn = _fn_of(call)
                if fn is None or _same(fn, f0) or not _far_tied(repo, m, fn, call, m0, f0):
                    continue
                if k in resolvers:      # started inside a promise's executor: the function that returns that promise
                    fn = _executor_outer(fn) or fn
                    if k[2] and _fn_name(fn) != k[2]:
                        continue
                ck, cl = (m.rel, fn.start_byte), (m.rel, call.start_byte)
                fns[ck], nodes[cl] = (m, fn), (m, call)
                callee_of[cl] = k
                out.append((ck, cl))
        return out

    def flow(k, cl):
        if (k, cl) not in memo:
            m, fn = fns[k]
            names, rets = _reply_names(m, fn, nodes[cl][1])
            if not rets and names and _resolves(fn, names):
                rets = True         # handed to a queued promise's resolve (`item.resolve(reply)`): see the queue's callers
                resolvers.add(k)
            elif not rets and callee_of.get(cl) in resolvers and _queues(fn):
                rets = True         # the method that queued the promise and started the work: it returns the reply
            memo[(k, cl)] = (names, rets)
        return memo[(k, cl)]

    def parses(k, cl):
        m, fn = fns[k]
        got = _far_parse(m, fn, nodes[cl][1], flow(k, cl)[0])
        return [got] if got else []

    ncall = {k: len(callers(k)) for k in list(sd)}
    direct = {(s["file"], s["line"]): s for *_, s in seeds if not s.get("via")}
    relayed = {i for k, ids in sd.items() if k in resolvers for i in ids}
    for p in RF.follow(sd, callers, lambda k, cl: flow(k, cl)[1], parses):
        for i in p.pop("requests"):
            site = seeds[i][3]
            u = site.get("usage") or {}
            js = u.get("json") or {}
            if (js.get("file"), js.get("line")) != (p["file"], p["line"]):
                site.setdefault("far_json", []).append(p)
                v = direct.get(((site.get("via") or {}).get("file"), (site.get("via") or {}).get("line"))) if i in relayed else None
                if v is not None and p not in v.get("far_json", []):
                    v.setdefault("far_json", []).append(p)      # the wrapper's own request, sent for the queue
                k = (seeds[i][0].rel, seeds[i][1].start_byte)
                # the function's only caller parses the text it hands back: a cut reply fails or goes on with the
                # parse's default there, it is not used as complete
                if ncall.get(k) == 1 and not u.get("on_cut") and p.get("on_bad") in ("fails", "default"):
                    u["on_cut"] = p["on_bad"]


def _resolves(fn, names: dict) -> bool:
    """A value of the reply handed to a promise's resolve function (`request.resolve(result.content)`, `resolve(text)`)."""
    for c in _walk(fn):
        if c.type == "call_expression" and re.search(r"(?:^|\.)resolve$", _t(c.child_by_field_name("function"))):
            an = c.child_by_field_name("arguments")
            if an is not None and an.named_children and _mentions(_t(an.named_children[0]), names):
                return True
    return False


def _executor_outer(fn):
    """The function around `new Promise(fn)`, when `fn` is the promise's executor."""
    p = fn.parent
    if p is None or p.type != "arguments" or p.parent is None or p.parent.type != "new_expression" or \
            _t(p.parent.child_by_field_name("constructor")) != "Promise":
        return None
    return _fn_of(p.parent)


def _queues(fn) -> bool:
    """A function that returns a new promise whose resolve it keeps for later (`return new Promise((resolve, reject) =>
    { queue.push({..., resolve}) })`): a queue's entry point."""
    for r in _walk(fn):
        if r.type == "return_statement" and r.named_children and _same(_fn_of(r), fn):
            v = _unwrap(r.named_children[0])
            if v is not None and v.type == "new_expression" and _t(v.child_by_field_name("constructor")) == "Promise" and \
                    re.search(r"\bresolve\b\s*[,:}]", _t(v)):
                return True
    return False


def _class_of(n):
    return next((a for a in _ancestors(n) if a.type in ("class_declaration", "class", "abstract_class_declaration")), None)


def _made_types(m: Mod, fn, obj) -> set:
    """The classes a receiver was made with: `new X()` in a local, or in `this.x = new X()` of the caller's class."""
    vals = []
    if obj is None:
        return set()
    if obj.type == "identifier":
        for n in _walk(fn) if fn is not None else []:
            if n.type == "variable_declarator" and _t(n.child_by_field_name("name")) == _t(obj):
                vals.append(n.child_by_field_name("value"))
    elif obj.type == "member_expression" and _t(obj.child_by_field_name("object")) == "this":
        prop = _t(obj.child_by_field_name("property"))
        cls = _class_of(obj)
        for n in _walk(cls) if cls is not None else []:
            if n.type == "assignment_expression" and _t(n.child_by_field_name("left")) == f"this.{prop}" or \
                    n.type == "public_field_definition" and _t(n.child_by_field_name("name")) == prop:
                vals.append(n.child_by_field_name("right") or n.child_by_field_name("value"))
    out = set()
    for v in vals:
        v = _unwrap(v)
        if v is not None and v.type == "await_expression" and v.named_children:
            v = _unwrap(v.named_children[0])
        if v is not None and v.type == "new_expression":
            c = v.child_by_field_name("constructor")
            nm = _t(c) if c is not None and c.type == "identifier" else ""
            got = (m.rel, nm) if nm and nm in m.decls() else m.imported(nm) if nm else None
            if got:
                out.add(got)
    return out


def _far_tied(repo: Repo, m: Mod, fn, call, wm: Mod, wfn) -> bool:
    f = _unwrap(call.child_by_field_name("function"))
    nm = _fn_name(wfn)
    if f is None:
        return False
    if f.type == "identifier":
        return (m is wm and wm.funcs.get(nm) == wfn) or (m.imported(nm) or ("", ""))[0] == wm.rel
    if f.type != "member_expression":
        return False
    obj = _unwrap(f.child_by_field_name("object"))
    if obj is not None and obj.type == "this":
        return m is wm and _class_of(call) is not None and _same(_class_of(call), _class_of(wfn))
    owner = _owner_types(repo, wm, wfn)
    if not owner:       # `import * as llm from "./llm"; llm.complete(...)`
        return obj is not None and obj.type == "identifier" and (m.imported(_t(obj)) or ("", ""))[0] == wm.rel and \
            wm.funcs.get(nm) == wfn
    return bool(owner & (_receiver_types(m, fn, obj) | _made_types(m, fn, obj) | _instance_types(m, fn, obj)))


def _mentions(text: str, names: dict) -> bool:
    for n, flds in names.items():
        if flds is None:
            if re.search(rf"(?<![\w$.]){re.escape(n)}(?![\w$])", text):
                return True
        elif re.search(rf"(?<![\w$.]){re.escape(n)}(?![\w$])(?!\s*\??\.)|(?<![\w$.]){re.escape(n)}\??\.(" + "|".join(map(re.escape, flds)) + r")(?![\w$])", text):
            return True
    return False


def _taint(lh, names: dict) -> None:
    lh = _unwrap(lh)
    if lh is None:
        return
    if lh.type in ("identifier", "shorthand_property_identifier_pattern"):
        names[_t(lh)] = None
    elif lh.type in ("object_pattern", "array_pattern"):
        for c in lh.named_children:
            if c.type == "pair_pattern":
                _taint(c.child_by_field_name("value"), names)
            elif c.type == "object_assignment_pattern":
                _taint(c.child_by_field_name("left"), names)
            else:
                _taint(c, names)
    elif lh.type == "member_expression":
        o = _unwrap(lh.child_by_field_name("object"))
        if o is not None and o.type == "identifier":
            cur = names.get(_t(o), set())
            if cur is not None:
                names[_t(o)] = cur | {_t(lh.child_by_field_name("property"))}
    elif lh.type == "subscript_expression":
        _taint(lh.child_by_field_name("object"), names)


def _assign(n):
    """(left, right) of an assignment-like node: a declaration, `=`, `+=`, `for (const x of ...)`."""
    if n.type == "variable_declarator":
        return n.child_by_field_name("name"), n.child_by_field_name("value")
    if n.type in ("assignment_expression", "augmented_assignment_expression"):
        return n.child_by_field_name("left"), n.child_by_field_name("right")
    if n.type == "for_in_statement":
        return n.child_by_field_name("left"), n.child_by_field_name("right")
    return None, None


def _reply_names(m: Mod, fn, call) -> tuple[dict, bool]:
    """The names that hold the value `call` returns in `fn` (set from it, then from them; not through an error or a
    stringify), and whether `fn` returns one of them (a return, or an arrow function's expression body)."""
    names: dict = {}
    st = next((a for a in _ancestors(call) if a.type in ("variable_declarator", "assignment_expression", "augmented_assignment_expression",
                                                        "for_in_statement", "return_statement", "statement_block", "expression_statement")
               + FN_TYPES), None)
    if st is None:
        return names, False
    if st.type == "return_statement":
        return names, _same(_fn_of(st), fn)
    if st.type in FN_TYPES:     # an arrow function whose body is the call: `() => client.complete(...)`
        return names, _same(st, fn) and st.child_by_field_name("body") is not None and st.child_by_field_name("body").type != "statement_block"
    lh, rh = _assign(st)
    if lh is None or rh is None or not (rh.start_byte <= call.start_byte < rh.end_byte):
        return names, False
    _taint(lh, names)
    stmts = [n for n in _walk(fn) if n.type in ("variable_declarator", "assignment_expression", "augmented_assignment_expression",
                                                "for_in_statement") and n.start_byte > call.end_byte]
    for _ in range(8):
        before = {k: (None if v is None else set(v)) for k, v in names.items()}
        for n in stmts:
            lh, rh = _assign(n)
            if lh is not None and rh is not None and not NOT_VALUE.search(_t(rh)) and not J.TOOL_ARGS.search(_t(rh)) and \
                    _mentions(_t(rh), names):
                _taint(lh, names)       # a tool call's arguments or what a tool returns are not the reply's text
        if names == before:
            break
    rets = False
    for r in _walk(fn):
        if r.type == "return_statement" and r.start_byte > call.end_byte and _same(_fn_of(r), fn) and r.named_children:
            v = r.named_children[0]
            if not NOT_VALUE.search(_t(v)) and _mentions(_t(v), names):
                rets = True
    return names, rets


def _parse_helper(m: Mod, f, depth: int = 0) -> bool:
    """A repository helper named for parsing that parses JSON: in its own body, or in a parse-named helper it calls (a
    hand-written tolerant parser: `parseReply -> parseList -> safeJson -> JSON.parse`), up to three hops."""
    nm = _t(f) if f is not None and f.type == "identifier" else ""
    if not nm or not PARSE_NAME.search(nm):
        return False
    target, om = m.funcs.get(nm), m
    if target is None:
        imp = m.imported(nm)
        om = m.repo.mod(imp[0]) if imp else None
        target = om.funcs.get(imp[1]) if om is not None else None
    if target is None:
        return False
    if PARSES.search(_t(target)):
        return True
    if depth >= 2:
        return False
    for c in _walk(target):
        if c.type == "call_expression":
            g = c.child_by_field_name("function")
            if g is not None and g.type == "identifier" and _t(g) != nm and _parse_helper(om, g, depth + 1):
                return True
    return False


def _bad(fn, n) -> str:
    """What a failed parse at `n` does: `fails` (no catch, or a catch that throws), `default` (a catch that goes on)."""
    nf = _t(n.child_by_field_name("function"))
    if nf.endswith("safeParse"):
        return "default"
    t = next((a for a in _ancestors(n) if a.type == "try_statement" and a.start_byte >= fn.start_byte), None)
    body = t.child_by_field_name("body") if t is not None else None
    if t is None or body is None or not (body.start_byte <= n.start_byte < body.end_byte):
        return "fails"
    handler = t.child_by_field_name("handler")
    return "fails" if handler is None or any(x.type == "throw_statement" for x in _walk(handler)) else "default"


JSON_MODE_IF = re.compile(r"\.\s*(?:json|jsonSchema|jsonMode|responseFormat|response_format|responseSchema)\b")
TOOL_BLOCK = re.compile(r"(?i)\btool_?(?:json|calls?|name|use|args?)\b|\bfunc(?:tion)?_?name\b")


def _rewritten(m: Mod, fn, n, arg, names: dict, call) -> bool:
    """Every reply name the parse reads was last set, before the parse, from a value that is not the reply's."""
    ids = {_t(x) for x in _walk(arg) if x.type == "identifier" and _t(x) in names}
    if not ids:
        return False
    idx = _write_index(m, fn)
    for nm in ids:
        ws = [w for w in idx.get(nm, ()) if w[1].start_byte < n.start_byte]
        if not ws:
            return False
        last = ws[-1]
        if last[1].start_byte <= call.start_byte < last[1].end_byte or last[2] is None or _mentions(_t(last[2]), names):
            return False
    return True


def _far_parse(m: Mod, fn, call, names: dict) -> dict | None:
    """The first parse as JSON of a value named in `names` after `call` in `fn` (a JSON reader, or a helper of the
    repository named for parsing that parses), as jsontext.info with function, on_bad and src; None if none."""
    for n in _walk(fn):
        if n.type != "call_expression" or n.end_byte <= call.start_byte or n == call:
            continue
        an = n.child_by_field_name("arguments")
        args = [a for a in (an.named_children if an is not None else []) if a.type != "comment"]
        arg = next((a for a in args if a.start_byte <= call.start_byte < a.end_byte or _mentions(_t(a), names)), None)
        if arg is None:
            continue
        f = _unwrap(n.child_by_field_name("function"))
        nf = _t(f)
        if not (J.is_json_call(nf) or _parse_helper(m, f)):
            continue
        if not (arg.start_byte <= call.start_byte < arg.end_byte) and _rewritten(m, fn, n, arg, names, call):
            continue        # the name was set again before the parse from something else (another block's `jsonStr`)
        blk = next((a for a in _ancestors(n) if a.type == "statement_block"), None)
        if blk is not None and blk.start_byte > fn.start_byte and TOOL_BLOCK.search(_t(blk.parent if blk.parent is not None and
                                                                                    blk.parent.type == "if_statement" else blk)):
            continue        # a tool call the model wrote in its text, recovered: not the reply's answer
        if any(a.type == "if_statement" and a.start_byte > fn.start_byte and
               a.child_by_field_name("condition") is not None and JSON_MODE_IF.search(_t(a.child_by_field_name("condition")))
               for a in _ancestors(n)):
            continue        # parsed only on the path that asks for JSON mode (`if (opts.json || opts.jsonSchema)`)
        before = m.b[fn.start_byte:n.start_byte].decode("utf-8", "replace")
        if re.search(r"\.getReader\(\)", before):
            continue        # a streamed body read chunk by chunk (server-sent events): what is parsed is one event, not the reply
        got = J.info(m.rel, n.start_point[0] + 1, _t(arg), before, "", nf)
        if got is None:
            continue
        return {**got, "function": _fn_name(fn), "symbol": _symbol(fn), "on_bad": _bad(fn, n),
                "src": {"file": m.rel, "line": call.start_point[0] + 1}}
    return None
