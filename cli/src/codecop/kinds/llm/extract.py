"""Discovery of the llm kind for Python (`ast`; nothing is imported or run): every request the code sends to a language
model, and the request as the code builds it.

A call site is one of:
  sdk       `<client>.chat.completions.create|parse(...)`, `<client>.responses.create|parse(...)` (OpenAI and every
            OpenAI-compatible client: Groq, DeepSeek, OpenRouter, Together, a local server), `<client>.messages.create|stream`
            (Anthropic), `<client>.models.generate_content(...)` (Google GenAI), `litellm.completion|acompletion`,
            `<client>.chat.complete(...)` (Mistral), `ollama.chat(...)`: with `model=`, `messages=`, `input=` or `contents=`
            (Twilio's `messages.create` has none of them)
  http      a POST whose URL ends at a model API's path (`/chat/completions`, `/v1/messages`, `:generateContent`,
            `/api/chat`), its payload the `json=` dict, or any call handed a payload shaped like a model request; a request
            object built first (`req = urllib.request.Request(...)`) is a site where it is sent (`urlopen(req)`), and a
            helper of the repository that sends the payload is named as `via`
  langchain `<runnable>.invoke|ainvoke|stream|astream|batch(...)` where the runnable holds a LangChain chat model
            (`ChatOpenAI(...)`, `init_chat_model(...)`, a value annotated `BaseChatModel`), wrapped, composed with a prompt
            template (`prompt | llm | parser`) or handed to an agent (`create_agent`); model and output limit are read from
            the constructor where it can be followed
  wrapper   a function of the repository that sends one of the above with a prompt it is handed: each caller of it is a
            site too, with the caller's arguments in place of the parameters (one call up)

The request is read into parts (prompt.py): text written in the code (literals, constants of the repository, prompt files it
reads by a fixed path, functions of the repository that return text) and values that change per call (parameters, the
request, the clock, the conversation). What the reader cannot follow is `unk` and never judged as changing.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ...discover.base import read_text
from ..calls.extract import _Aliases
from . import jsontext as J, prompt as P, replyflow as RF

TRIGGER = re.compile(r"openai|anthropic|claude_agent_sdk|claude_code_sdk|genai|generativeai|groq|mistral|litellm|ollama|together|deepseek|cohere|"
                     r"strands|chat/completions|/messages|generateContent|generativelanguage\.googleapis|/api/chat|chat\.completions|messages\.create|responses\.create|langchain|langgraph|llama_index|"
                     r"max_tokens|max_completion_tokens|max_output_tokens|['\"]messages['\"]|messages=|"
                     # a POST whose URL or body comes from another module (`client.post(f"{base}/{PATHS[route]}", json=build(..))`)
                     r"\.(?:post|stream|request)\(\s*(?:['\"]POST['\"]\s*,\s*)?[^)]*\bjson=")
CHAINS = {("chat", "completions", "create"): "openai_chat", ("chat", "completions", "parse"): "openai_chat",
          ("chat", "completions", "stream"): "openai_chat", ("responses", "create"): "openai_responses",
          ("responses", "parse"): "openai_responses", ("responses", "stream"): "openai_responses",
          ("messages", "create"): "anthropic", ("messages", "stream"): "anthropic", ("messages", "parse"): "anthropic",
          ("models", "generate_content"): "gemini", ("models", "generate_content_stream"): "gemini",
          ("aio", "models", "generate_content"): "gemini", ("chat", "complete"): "openai_chat", ("chat", "complete_async"): "openai_chat",
          ("converse",): "openai_chat", ("converse_stream",): "openai_chat"}     # boto3 bedrock-runtime Converse (`_converse`)
# OpenAI Assistants: the methods that start a run on a thread, or hand a run its tool outputs
RUNS = {"create", "stream", "create_and_poll", "create_and_stream", "submit_tool_outputs", "submit_tool_outputs_stream", "submit_tool_outputs_and_poll"}
# The older Google SDK (google.generativeai, Vertex AI's generative_models): `model.generate_content(contents, generation_config=..)`.
LEGACY_GEMINI = re.compile(r"^\s*(?:import|from)\s+(?:google\.generativeai|vertexai(?:\.preview)?\.generative_models)\b", re.M)
FUNCS = {"litellm.completion": "openai_chat", "litellm.acompletion": "openai_chat", "ollama.chat": "openai_chat",
         "ollama.AsyncClient.chat": "openai_chat"}
NEEDS = {"model", "messages", "input", "contents", "modelId"}
# A model API's path where the URL ends (a query string may follow): `/api/chat/sessions` is an app's own route, not Ollama's.
ENDPOINTS = ((re.compile(r"/chat/completions(?![\w/-])"), "openai_chat"), (re.compile(r"/v1/messages(?![\w/-])"), "anthropic"),
             (re.compile(r":(stream)?[gG]enerateContent\b"), "gemini"), (re.compile(r"/api/chat(?![\w/-])"), "openai_chat"),
             (re.compile(r"/v1/responses(?![\w/-])"), "openai_responses"),
             (re.compile(r"generativelanguage\.googleapis\.com/v\w+/interactions(?![/\w])"), "gemini"))
GEMINI_URL_MODEL = re.compile(r"/models/([\w.-]+):(?:stream)?[gG]enerate")
THINK_OFF = re.compile(r"""^(None|False|0|['"](none|disabled|off)['"])$|['"]type['"]\s*:\s*['"](disabled|between_tools)['"]|budget(_tokens)?['"]?\s*[:=]\s*0\b|"""
                       r"""^(?:\{|dict\()\s*['"]?(?:enabled|enable_thinking|thinking)['"]?\s*[:=]\s*False\s*,?\s*[})]$""")
CAP_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens", "num_predict", "max_new_tokens")
STRUCT_KEYS = ("response_format", "response_schema", "response_json_schema", "text_format", "tools", "tool_choice", "functions")
CLOCK = re.compile(r"^(datetime(\.datetime)?\.(now|utcnow|today)|date(time)?\.date\.today|date\.today|time\.(time|strftime|ctime|localtime)|"
                   r"uuid\.uuid[14]|random\.\w+|secrets\.\w+)$")
FINISH = re.compile(r"finish_reason|stop_reason|finishReason|stopReason|incomplete_details|\.status\s*==\s*['\"]incomplete|"
                    r"\bis_truncated\b|truncat")
TEXT_USE = re.compile(r"\.choices\s*\[|\[\s*['\"]choices['\"]\s*\]|\.content\b|\.text\b|output_text|\[\s*['\"](content|text)['\"]\s*\]|"
                      r"\.output\b|\.message\b|candidates")
PARSE = re.compile(r"json\.loads|model_validate_json|parse_raw|json_repair|literal_eval|orjson\.loads|ujson\.loads")
MSG_CLASSES = {"SystemMessage": "system", "HumanMessage": "user", "AIMessage": "assistant", "ChatMessage": "user"}
MAX_STEPS = 20000
MAX_DEPTH = 5
# Configuration read from a file: the same on every call of a run (`config = load_config()`, `yaml.safe_load(open(PATH))`).
LOADERS = re.compile(r"^(yaml\.(safe_)?load|json\.loads?|tomllib\.loads?|tomli\.loads?|toml\.loads?|configparser\.\w+)$")
BUILTIN_NAMES = {"str", "int", "float", "bool", "len", "round", "max", "min", "sorted", "list", "dict", "set", "tuple", "sum", "abs",
                 "open", "Path", "repr", "any", "all", "enumerate", "zip", "range", "True", "False", "None"}
# A date format with no time of day: the same on every call of a day, longer than any prompt cache keeps a prefix.
TIME_OF_DAY = re.compile(r"%-?[HIMSfpXcTsRrklzZ]")


def sites(root: Path, by_lang: dict, log=None, max_callers: int = 50) -> list[dict]:
    try:
        return python_sites(Path(root), list((by_lang or {}).get("python") or []), max_callers=max_callers)
    except Exception as e:      # noqa: BLE001
        if log:
            log(f"llm: python extraction stopped ({type(e).__name__}: {e})")
        return []


EXCEPT_BARE = re.compile(r"(?m)^(\s*except\*?\s+)([\w.]+(?:\s*,\s*[\w.]+)+)\s*:")


_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _walk(node):
    """`ast.walk(node)`, in the same order. The nodes of a module, a class or a function are listed once and kept on the
    node: the readers below walk the same function for every name and every call they follow."""
    if isinstance(node, _SCOPES):
        got = node.__dict__.get("_nodes")
        if got is None:
            got = node._nodes = tuple(ast.walk(node))
        return got
    return ast.walk(node)


class Repo:
    """Parsed files on demand, and dotted module names to files."""

    def __init__(self, root: Path, files: list[str]):
        self.root, self.files = root, files
        self.mods: dict[str, _Mod | None] = {}

    def mod(self, rel: str):
        if rel not in self.mods:
            src = read_text(self.root / rel)
            try:
                self.mods[rel] = _Mod(self, rel, src, ast.parse(src)) if src else None
            except SyntaxError:
                # Python 3.14 (PEP 758) allows `except A, B:` unparenthesised; read it as `except (A, B):` (lines unchanged)
                src2 = EXCEPT_BARE.sub(r"\1(\2):", src)
                try:
                    self.mods[rel] = _Mod(self, rel, src2, ast.parse(src2)) if src2 != src else None
                except (SyntaxError, ValueError, RecursionError):
                    self.mods[rel] = None
            except (ValueError, RecursionError):
                self.mods[rel] = None
        return self.mods[rel]

    def module_file(self, dotted: str, here: str = "", level: int = 0) -> str:
        if level:
            base = Path(here).parent
            for _ in range(level - 1):
                base = base.parent
            stem = (base / dotted.replace(".", "/")) if dotted else base
            for cand in (f"{stem}.py", f"{stem}/__init__.py"):
                if cand in self._set:
                    return cand
            return ""
        found = self.__dict__.setdefault("_by_dotted", {})       # asked for every import of every call it follows: once each
        if dotted not in found:
            tail = dotted.replace(".", "/")
            hits = [f for f in self.files if f.endswith(f"{tail}.py") or f.endswith(f"{tail}/__init__.py")]
            hits = [f for f in hits if f == f"{tail}.py" or f == f"{tail}/__init__.py" or f.endswith(f"/{tail}.py") or f.endswith(f"/{tail}/__init__.py")]
            found[dotted] = hits[0] if len(hits) == 1 else ""
        return found[dotted]

    @property
    def _set(self):
        if not hasattr(self, "_fs"):
            self._fs = set(self.files)
        return self._fs


class _Mod:
    def __init__(self, repo: Repo, rel: str, src: str, tree):
        self.repo, self.rel, self.src, self.tree = repo, rel, src, tree
        self.al = _Aliases(tree)
        self._has: dict[str, bool] = {}
        self.parents: dict = {}
        for p in _walk(tree):
            for c in ast.iter_child_nodes(p):
                self.parents[c] = p
        self.consts: dict[str, ast.expr] = {}
        self.funcs: dict[str, ast.AST] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        for st in tree.body:
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                self.consts[st.targets[0].id] = st.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                self.consts[st.target.id] = st.value
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.funcs[st.name] = st
            elif isinstance(st, ast.ClassDef):
                self.classes[st.name] = st
        self.imports: dict[str, tuple[str, str, int]] = {}      # local name -> (module, attr, level)
        for n in _walk(tree):
            if isinstance(n, ast.ImportFrom):
                for a in n.names:
                    self.imports[a.asname or a.name] = (n.module or "", a.name, n.level or 0)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    self.imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], "", 0)

    def has(self, word: str) -> bool:
        """Whether the file's text holds `word`: asked for every call of the file, searched once."""
        got = self._has.get(word)
        if got is None:
            got = self._has[word] = word in self.src
        return got

    def chain(self, n):
        p = self.parents.get(n)
        while p is not None:
            yield p
            p = self.parents.get(p)

    def func_of(self, n):
        return next((a for a in self.chain(n) if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef))), None)

    def class_of(self, n):
        return next((a for a in self.chain(n) if isinstance(a, ast.ClassDef)), None)

    def where(self, n) -> str:
        return f"{self.rel}:{getattr(n, 'lineno', 0)}"

    def imported(self, name: str):
        """(module, attr) a local name was imported from, when the module is a file of the repository."""
        got = self.imports.get(name)
        if not got:
            return None
        module, attr, level = got
        if attr:
            f = self.repo.module_file(module, self.rel, level)
            other = self.repo.mod(f) if f and f != self.rel else None
            if other is not None and (attr in other.consts or attr in other.funcs or attr in other.classes):
                return f, attr
            sub = self.repo.module_file(f"{module}.{attr}" if module else attr, self.rel, level)     # `from . import prompts`
            return (sub, "") if sub else None
        f = self.repo.module_file(module)
        return (f, "") if f else None


def _settings_field(m, name: str, attr: str, depth: int = 0):
    """(module, default value) of `attr` on a module-level settings object `name = Settings(...)` (a class of the
    repository: pydantic settings, a dataclass), when the call does not set it: the default stands for it."""
    if depth > 3:
        return None
    val = m.consts.get(name)
    if val is None:
        got = m.imported(name)
        other = m.repo.mod(got[0]) if got and got[1] else None
        return _settings_field(other, got[1], attr, depth + 1) if other is not None else None
    if isinstance(val, ast.Call) and isinstance(val.func, ast.Attribute) and val.func.attr == "get_settings":
        return None
    if not (isinstance(val, ast.Call) and isinstance(val.func, ast.Name)) or any(k.arg == attr for k in val.keywords):
        return None
    cls_m, cls = m, m.classes.get(val.func.id)
    if cls is None:
        got = m.imported(val.func.id)
        cls_m = m.repo.mod(got[0]) if got and got[1] else None
        cls = cls_m.classes.get(got[1]) if cls_m is not None else None
    for st in cls.body if cls is not None else []:
        tgt = st.target if isinstance(st, ast.AnnAssign) else st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1 else None
        if isinstance(tgt, ast.Name) and tgt.id == attr and st.value is not None:
            v = st.value
            if isinstance(v, ast.Call) and getattr(v.func, "id", getattr(v.func, "attr", "")) == "Field":
                v = v.args[0] if v.args else next((k.value for k in v.keywords if k.arg == "default"), None)
            return (cls_m, v) if v is not None else None
    return None


def _env(m, e) -> bool:
    """An environment read: os.getenv(...), os.environ.get(...), os.environ[...]."""
    if isinstance(e, ast.Subscript):
        e = e.value
    elif isinstance(e, ast.Call):
        e = e.func
    else:
        return False
    s = m.al.resolve(e) if hasattr(m, "al") else ""
    return bool(re.match(r"^(os\.getenv|os\.environ(\.get)?|getenv|environ(\.get)?)$", s or ast.unparse(e)))


def _params(fn) -> list[str]:
    a = fn.args
    return [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs if x.arg not in ("self", "cls")] + \
        [x.arg for x in (a.vararg, a.kwarg) if x is not None]


def _param_default(fn, name: str):
    """The default value of a parameter of `fn` (None when it has none)."""
    if fn is None:
        return None
    a = fn.args
    pos = a.posonlyargs + a.args
    for p, d in zip(pos[len(pos) - len(a.defaults):], a.defaults):
        if p.arg == name:
            return d
    return next((d for p, d in zip(a.kwonlyargs, a.kw_defaults) if p.arg == name and d is not None), None)


def _init_set(m, e):
    """(`__init__`, value) of `self.x` set once in the class, in `__init__`; None otherwise."""
    if not (isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id == "self"):
        return None
    cls = m.class_of(e)
    if cls is None:
        return None
    sets = [a for a in _walk(cls) if isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None and any(
        isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and t.attr == e.attr
        for t in (a.targets if isinstance(a, ast.Assign) else [a.target]))]
    fn = m.func_of(sets[0]) if len(sets) == 1 else None
    return (fn, sets[0]) if fn is not None and fn.name == "__init__" else None


def _in_loop(m: _Mod, n, fn) -> bool:
    for a in m.chain(n):
        if a is fn:
            return False
        if isinstance(a, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
            return True
    return False


def _in_if(m: _Mod, n, fn) -> bool:
    for a in m.chain(n):
        if a is fn:
            return False
        if isinstance(a, (ast.If, ast.IfExp, ast.Match)) or type(a).__name__ == "match_case":
            return True
    return False


def _stmt_of(m: _Mod, n):
    cur = n
    for a in m.chain(n):
        if isinstance(cur, ast.stmt):
            return cur
        cur = a
    return cur


def _write_index(m, fn) -> dict:
    """Every statement of `fn` that writes a name, by name, in source order: built once per function."""
    cache = m.__dict__.setdefault("_writes_by_fn", {})
    if id(fn) in cache:
        return cache[id(fn)]
    by: dict[str, list] = {}
    for n in _walk(fn):
        if not getattr(n, "lineno", 0):
            continue
        for name, w in _writes_of(n):
            by.setdefault(name, []).append(w)
    for v in by.values():
        v.sort(key=lambda x: (x[1].lineno, x[1].col_offset))
    cache[id(fn)] = by
    return by


def _writes_of(n) -> list:
    out = []
    if isinstance(n, ast.Assign):
        out += [(t.id, ("set", n, n.value)) for t in n.targets if isinstance(t, ast.Name)]
        out += [(t.elts[0].id, ("first", n, n.value)) for t in n.targets
                if isinstance(t, ast.Tuple) and t.elts and isinstance(t.elts[0], ast.Name) and isinstance(n.value, ast.Call)]
    elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
        out.append((n.target.id, ("set", n, n.value)))
    elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and isinstance(n.op, ast.Add):
        out.append((n.target.id, ("add", n, n.value)))
    elif isinstance(n, (ast.With, ast.AsyncWith)):
        out += [(it.optional_vars.id, ("set", n, it.context_expr)) for it in n.items if isinstance(it.optional_vars, ast.Name)]
    elif isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(n.target, ast.Name):
        out.append((n.target.id, ("loopvar", n, n.iter)))
    elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) \
            and isinstance(n.value.func.value, ast.Name) and n.value.func.attr in ("append", "extend", "insert") and n.value.args:
        out.append((n.value.func.value.id, (n.value.func.attr, n, n.value.args[-1])))
    return out


class Render:
    """Reads an expression into prompt parts, in the context of one function (its locals and parameters) of one file."""

    def __init__(self, m: _Mod, fn, at_line: int, bind: dict | None = None, depth: int = 0, work: dict | None = None):
        self.m, self.fn, self.at, self.bind, self.depth = m, fn, at_line, bind or {}, depth
        self.work = work if work is not None else {"steps": 0}     # shared by one request's reading
        self.params = set(_params(fn)) if fn is not None else set()
        self.used: set[str] = set()
        self.bind_msgs: dict = {}      # a message list a caller hands to a parameter, roles kept (`_callers`)

    # --- locals ---------------------------------------------------------------------------------------------------
    def _writes(self, name: str) -> list:
        """Statements of the function, before the line, that write `name`: assignments, `+=`, and list mutations."""
        if self.fn is None:
            return []
        return [w for w in _write_index(self.m, self.fn).get(name, ()) if w[1].lineno < self.at]

    def _before(self, st, read, *a):
        """`read(*a)` as of the statement `st` (its writes only): `x = [*x, y]` reads the x written before it."""
        keep, self.at = self.at, min(self.at, st.lineno)
        try:
            return read(*a)
        finally:
            self.at = keep

    def _sub(self, fn, bind, at=None):
        r = Render(self.m, fn, at or self.at, bind, self.depth + 1, self.work)
        return r

    # --- text -----------------------------------------------------------------------------------------------------
    def text(self, e) -> list[P.Part]:
        if self.depth > MAX_DEPTH or e is None:
            return P.unk("deep", self.m.where(e) if e is not None else "")
        self.work["steps"] += 1
        if self.work["steps"] > MAX_STEPS:      # a prompt built from more steps than this is not read (counted, not guessed)
            return P.unk("too many steps to read", self.m.where(e))
        w = self.m.where(e)
        if isinstance(e, ast.Constant):
            return P.lit(e.value if isinstance(e.value, str) else "" if e.value is None else str(e.value), w)
        if isinstance(e, ast.JoinedStr):
            out = []
            for v in e.values:
                if isinstance(v, ast.FormattedValue):
                    got = self.text(v.value)
                    spec = P.text_of(self.text(v.format_spec)) if v.format_spec is not None else ""
                    if spec and not TIME_OF_DAY.search(spec) and len(got) == 1 and got[0].kind == P.VAR and CLOCK.match(got[0].text.removesuffix("()")):
                        got = P.same(f"{got[0].text} as a date", w)      # today's date: the same on every call of the day
                    out += got
                else:
                    out += self.text(v)
            return out
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            terms = [e.right]       # `a + b + c + ...` nests to the left: read flat, so a long concatenation does not recurse
            while isinstance(e.left, ast.BinOp) and isinstance(e.left.op, ast.Add):
                e = e.left
                terms.append(e.right)
            out = self.text(e.left)
            for t in reversed(terms):
                out += self.text(t)
            return out
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Mod):
            tmpl = self.text(e.left)
            if P.static(tmpl):
                parts = re.split(r"%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdrifx]", P.text_of(tmpl))
                out = []
                for i, s in enumerate(parts):
                    out += P.lit(s, w) + (P.var(ast.unparse(e.right), w) if i < len(parts) - 1 else [])
                return out
            return P.var(ast.unparse(e)[:80], w)
        if isinstance(e, ast.IfExp):
            return P.either(self.text(e.body), self.text(e.orelse), ast.unparse(e)[:80], w)
        if isinstance(e, ast.Name):
            return self.name(e.id, e)
        if isinstance(e, ast.Attribute):
            return self.attr(e)
        if isinstance(e, ast.Subscript):
            return self.subscript(e)
        if isinstance(e, ast.Call):
            return self.call(e)
        if isinstance(e, (ast.List, ast.Tuple)):
            out = []
            for x in e.elts:
                out += self.text(x)
            return out
        if isinstance(e, ast.Dict):
            return self.json_of(e)
        if isinstance(e, ast.BoolOp) and isinstance(e.op, ast.Or) and len(e.values) == 2 and _env(self.m, e.values[0]):
            got = self.text(e.values[1])
            if P.static(got):
                return got      # an environment override: the same on every call; the code's default stands for it
        if isinstance(e, ast.BoolOp) and isinstance(e.op, ast.Or) and len(e.values) == 2 and isinstance(e.values[0], ast.Name) and \
                e.values[0].id in self.params and e.values[0].id not in self.bind and \
                isinstance(_param_default(self.fn, e.values[0].id), ast.Constant) and _param_default(self.fn, e.values[0].id).value is None:
            got = self.text(e.values[1])
            if P.static(got):
                return got      # `system_prompt or SYSTEM_PROMPT`, the parameter None unless a caller passes it: the code's default
        if isinstance(e, ast.BoolOp):
            got = [self.text(x) for x in e.values]
            if all(P.static(g) for g in got):
                return max(got, key=lambda g: len(P.text_of(g)))
            if self.work.get("defaults") and isinstance(e.op, ast.Or) and P.static(got[-1]) and P.text_of(got[-1]):
                return got[-1]      # `model or DEFAULT_MODEL`: the code's default stands for a configured model
            if self._same_expr(e):
                return P.same(ast.unparse(e)[:80], w)
            return P.var(ast.unparse(e)[:80], w)
        if isinstance(e, ast.Await):
            return P.var(ast.unparse(e)[:80], w)
        return self._fallback(e)

    def _fallback(self, e) -> list[P.Part]:
        """An expression the reader does not follow: changing per call when it reads a parameter or a local of the
        function (a comprehension over the request, a call on it), else not read."""
        w = self.m.where(e)
        names = {n.id for n in _walk(e) if isinstance(n, ast.Name)}
        if names & (self.params | set(self.bind)) or any(self._writes(n) for n in names if n not in ("self", "cls")):
            if self._same_expr(e):
                return P.same(ast.unparse(e)[:80], w)
            self.used |= names & self.params
            return P.var(ast.unparse(e)[:80], w)
        return P.unk(ast.unparse(e)[:80], w)

    # --- the same on every call of a run -----------------------------------------------------------------------------
    def _same_expr(self, e, depth: int = 0) -> bool:
        """An expression the same on every call of a run: configuration read from a file at a fixed path, or values derived
        only from locals set from it (`edu = config.get("education") or {}`; `round(words * 1.3)`)."""
        if depth > 3 or self.fn is None:
            return False
        if isinstance(e, ast.Call) and self._loads_config(e):
            return True
        names = {n.id for n in _walk(e) if isinstance(n, ast.Name)} - BUILTIN_NAMES - {"self", "cls"}
        names = {n for n in names if self._writes(n) or n in self.params or n in self.bind}
        return bool(names) and all(self._same_name(n, depth + 1) for n in names)

    def _same_name(self, name: str, depth: int) -> bool:
        if name in self.params or name in self.bind:
            return False
        ws = self._writes(name)
        return bool(ws) and all(v == "set" and not _in_loop(self.m, st, self.fn) and self._same_expr(val, depth) for v, st, val in ws)

    def _fixed(self, e, depth: int = 0) -> bool:
        """No value that changes per call: constants, module names, builtins, and locals set only from such values."""
        for n in _walk(e):
            if not isinstance(n, ast.Name) or n.id in BUILTIN_NAMES:
                continue
            if n.id in self.params or n.id in self.bind:
                return False
            ws = self._writes(n.id)
            if ws and (depth > 2 or not all(v == "set" and self._fixed(val, depth + 1) for v, _st, val in ws)):
                return False
        return True

    def _loads_config(self, call: ast.Call) -> bool:
        """A parser reading a file at a fixed path (`yaml.safe_load(open(PATH))`), or a function of the repository called with
        fixed arguments whose body reads one (`load_config()`)."""
        if not all(self._fixed(a) for a in list(call.args) + [k.value for k in call.keywords]):
            return False
        dotted = self.m.al.resolve(call.func) or ast.unparse(call.func)
        if LOADERS.match(dotted):
            return True
        got = _repo_def(self.m, call.func) if isinstance(call.func, ast.Name) else None
        return got is not None and any(isinstance(n, ast.Call) and LOADERS.match(got[0].al.resolve(n.func) or ast.unparse(n.func))
                                       for n in _walk(got[1]))

    def _first_item(self, e) -> list[P.Part] | None:
        """The first of a fixed list (`for model in ["a", "b"]`, `for model in MODELS`)."""
        if isinstance(e, ast.Name):
            ws = [v for v in self._writes(e.id) if v[0] == "set"]
            e = ws[-1][2] if len(ws) == 1 else self.m.consts.get(e.id, e)
        if isinstance(e, (ast.List, ast.Tuple)) and e.elts:
            got = self.text(e.elts[0])
            return got if P.static(got) and P.text_of(got) else None
        return None

    def name(self, name: str, node) -> list[P.Part]:
        w = self.m.where(node)
        if name in self.bind:
            return self.bind[name]
        writes = self._writes(name)
        if writes:
            sets = [x for x in writes if x[0] == "set"]
            if len(sets) > 1 and any(_in_if(self.m, x[1], self.fn) for x in sets):
                rendered = [self._before(x[1], self.text, x[2]) for x in sets]     # each as of its own statement (`s = (s + t).strip()`)
                if all(P.static(r) for r in rendered):
                    return max(rendered, key=lambda r: len(P.text_of(r)))
                return P.var(name, w)
            out: list[P.Part] = []
            for verb, st, val in writes:
                if verb == "loopvar":
                    first = self._first_item(val) if self.work.get("defaults") else None
                    return first if first is not None else P.var(name, w)      # a model tried first, then fallbacks
                # in a loop: built across turns, unless set afresh from values that do not read it (`prompt = build(x)` in a retry loop)
                fresh = verb == "set" and not any(isinstance(n, ast.Name) and n.id == name for n in _walk(val))
                piece = P.var(f"{name} (built in a loop)", self.m.where(st)) if not fresh and _in_loop(self.m, st, self.fn) else None
                if verb == "set":
                    out = piece or self._before(st, self.text, val)
                elif verb in ("add", "append", "extend"):
                    out = out + (piece or self._before(st, self.text, val))
                elif verb == "insert":
                    out = (piece or self._before(st, self.text, val)) + out
            return out
        if name in self.params:
            self.used.add(name)
            d = _param_default(self.fn, name) if self.work.get("defaults") else None
            if d is not None:       # the model a function uses when the caller passes none
                got = Render(self.m, None, 10**9, {}, self.depth + 1, self.work).text(d)
                if P.static(got) and P.text_of(got):
                    return got
            return P.var(name, w)
        if name in self.m.consts and self.depth <= MAX_DEPTH:
            return self._sub(None, {}).text(self.m.consts[name])
        got = self.m.imported(name)
        if got:
            other = self.m.repo.mod(got[0])
            if other is not None and got[1] in other.consts:
                return Render(other, None, 10**9, {}, self.depth + 1, self.work).text(other.consts[got[1]])
        return P.unk(name, w)

    def attr(self, e: ast.Attribute) -> list[P.Part]:
        w = self.m.where(e)
        v = e.value
        if isinstance(v, ast.Name) and v.id in ("self", "cls"):
            cls = self.m.class_of(e)
            if cls is not None:
                for st in cls.body:      # a class constant
                    if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == e.attr for t in st.targets):
                        return self._sub(None, {}).text(st.value)
                init = _init_set(self.m, e)
                if init is not None:
                    fn, st = init
                    got = Render(self.m, fn, st.lineno + 1, {}, self.depth + 1, self.work).text(st.value)
                    return P.var(f"self.{e.attr}", w) if not P.static(got) else got
            return P.var(f"self.{e.attr}", w)
        if isinstance(v, ast.Name) and v.id not in self.params and v.id not in self.bind and not self._writes(v.id):
            field = _settings_field(self.m, v.id, e.attr)
            if field is not None:       # `settings.model`, settings = Settings(): the field's default
                return Render(field[0], None, 10**9, {}, self.depth + 1, self.work).text(field[1])
        if isinstance(v, ast.Name):
            got = self.m.imported(v.id)
            if got and not got[1]:      # `import app.prompts as prompts; prompts.SYSTEM`
                other = self.m.repo.mod(got[0])
                if other is not None and e.attr in other.consts:
                    return Render(other, None, 10**9, {}, self.depth + 1, self.work).text(other.consts[e.attr])
            if v.id in self.m.classes:
                for st in self.m.classes[v.id].body:
                    if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == e.attr for t in st.targets):
                        return self._sub(None, {}).text(st.value)
            if v.id in self.params or v.id in self.bind:
                self.used.add(v.id)
                return P.var(ast.unparse(e)[:80], w)
        return self._fallback(e)

    def subscript(self, e: ast.Subscript) -> list[P.Part]:
        w = self.m.where(e)
        key = e.slice
        if isinstance(key, ast.Constant) and isinstance(e.value, ast.Name):
            d = None
            if e.value.id in self.m.consts:
                d = self.m.consts[e.value.id]
            if isinstance(d, ast.Dict):
                for k, v in zip(d.keys, d.values):
                    if isinstance(k, ast.Constant) and k.value == key.value:
                        return self._sub(None, {}).text(v)
        if isinstance(e.value, ast.Name) and isinstance(e.value.ctx, ast.Load) and (e.value.id in self.params or e.value.id in self.bind):
            self.used.add(e.value.id)
            return P.var(ast.unparse(e)[:80], w)
        if isinstance(e.value, ast.Name) and e.value.id in self.m.consts and isinstance(self.m.consts[e.value.id], ast.Dict):
            d = self.m.consts[e.value.id]
            vals = [self._sub(None, {}).text(v) for v in d.values]
            if vals and all(P.static(v) for v in vals):        # one of a table of fixed prompts, chosen per call
                return max(vals, key=lambda r: len(P.text_of(r)))
        got = self.m.imported(e.value.id) if isinstance(e.value, ast.Name) and e.value.id not in self.params else None
        other = self.m.repo.mod(got[0]) if got else None
        if other is not None and isinstance(other.consts.get(got[1]), ast.Dict) and self.depth <= MAX_DEPTH:
            d = other.consts[got[1]]       # the same, a table imported from another module of the repository
            vals = [Render(other, None, 10**9, {}, self.depth + 1, self.work).text(v) for v in d.values]
            if vals and all(P.static(v) for v in vals):
                if isinstance(key, ast.Constant):
                    hit = [v for k, v in zip(d.keys, vals) if isinstance(k, ast.Constant) and k.value == key.value]
                    if hit:
                        return hit[0]
                return max(vals, key=lambda r: len(P.text_of(r)))
        return self._fallback(e)

    def call(self, e: ast.Call) -> list[P.Part]:
        w = self.m.where(e)
        f = e.func
        if _env(self.m, e) and len(e.args) > 1:
            got = self.text(e.args[1])
            if P.static(got):
                return got      # os.getenv("NAME", default): the default stands for the environment's value
        if self.work.get("defaults") and isinstance(f, ast.Attribute) and f.attr == "get" and len(e.args) == 2:
            got = self.text(e.args[1])
            if P.static(got) and P.text_of(got):
                return got      # `config.get("model", "x")`: the code's default stands for a configured model
        dotted = self.m.al.resolve(f) or (f.id if isinstance(f, ast.Name) else "")
        if CLOCK.match(dotted) or CLOCK.match(ast.unparse(f)):
            if re.search(r"date\.today$", dotted or ast.unparse(f)):
                return P.same(f"{ast.unparse(f)}()", w)        # today's date: the same on every call of the day
            return P.var(f"{ast.unparse(f)}()", w)
        if isinstance(f, ast.Attribute) and f.attr == "strftime" and e.args:
            fmt, got = self.text(e.args[0]), self.text(f.value)
            if P.static(fmt) and not TIME_OF_DAY.search(P.text_of(fmt)) and len(got) == 1 and got[0].kind == P.VAR and \
                    CLOCK.match(got[0].text.removesuffix("()")):
                return P.same(f"{got[0].text} as a date", w)
        if isinstance(f, ast.Attribute):
            if f.attr == "format":
                tmpl = self.text(f.value)
                if P.static(tmpl):
                    kw = {k.arg: k.value for k in e.keywords if k.arg}
                    out, pos = [], 0
                    for piece in re.split(r"(\{[^{}]*\})", P.text_of(tmpl).replace("{{", "\x00").replace("}}", "\x01")):
                        if piece.startswith("{") and piece.endswith("}"):
                            field = piece[1:-1].split(":")[0].split("!")[0]
                            if field in kw:
                                out += self.text(kw[field])
                            elif field == "" and pos < len(e.args):
                                out += self.text(e.args[pos])
                                pos += 1
                            elif field.isdigit() and int(field) < len(e.args):
                                out += self.text(e.args[int(field)])
                            else:
                                out += P.var(field or "{}", w)
                        else:
                            out += P.lit(piece.replace("\x00", "{").replace("\x01", "}"), w)
                    return out
                return P.var(ast.unparse(e)[:80], w)
            if f.attr in ("strip", "lstrip", "rstrip", "lower", "upper", "replace") and f.attr != "replace":
                return self.text(f.value)
            if f.attr == "replace":
                return self.text(f.value) if P.static(self.text(f.value)) and all(P.static(self.text(a)) for a in e.args) else P.var(ast.unparse(e)[:80], w)
            if f.attr == "join" and e.args:
                sep = self.text(f.value)
                arg = e.args[0]
                items = None
                if isinstance(arg, (ast.List, ast.Tuple)):
                    items = [self.text(x) for x in arg.elts]
                elif isinstance(arg, ast.Name):
                    items = self._items(arg.id)
                if items is not None and P.static(sep):
                    out = []
                    for i, it in enumerate(items):
                        out += (sep if i else []) + it
                    return out
                return P.same(ast.unparse(e)[:80], w) if self._same_expr(e) else P.var(ast.unparse(e)[:80], w)
            if f.attr in ("read_text", "read") and not e.args:
                path = self._path(f.value)
                if path:
                    return P.lit(path, w)
            if f.attr == "render" and isinstance(f.value, ast.Call) and isinstance(f.value.func, ast.Attribute) \
                    and f.value.func.attr == "get_template" and f.value.args and isinstance(f.value.args[0], ast.Constant):
                src = self._find_file(str(f.value.args[0].value))
                if src is not None:
                    out = []
                    for piece in re.split(r"(\{\{.*?\}\}|\{%.*?%\})", src, flags=re.S):
                        out += P.var(piece[:40], w) if piece.startswith(("{{", "{%")) else P.lit(piece, w)
                    return out
            if isinstance(f.value, ast.Name) and f.value.id not in ("self", "cls"):
                got = self.m.imported(f.value.id)       # `prompts.build_system(...)`: a function of a module of the repository
                if got and not got[1]:
                    other = self.m.repo.mod(got[0])
                    if other is not None and f.attr in other.funcs:
                        return self._returns(other, other.funcs[f.attr], e)
            if isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
                cls = self.m.class_of(e)
                meth = next((s for s in (cls.body if cls else []) if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == f.attr), None)
                if meth is not None:
                    return self._returns(self.m, meth, e)
        if dotted in ("textwrap.dedent", "inspect.cleandoc", "str", "dedent", "cleandoc") and e.args:
            return self.text(e.args[0])
        if dotted in ("json.dumps", "orjson.dumps") and e.args:
            got = self.text(e.args[0])
            return got if P.static(got) else P.var(ast.unparse(e)[:80], w)
        if isinstance(f, ast.Name):
            if f.id in self.m.funcs:
                return self._returns(self.m, self.m.funcs[f.id], e)
            got = self.m.imported(f.id)
            if got and got[1]:
                other = self.m.repo.mod(got[0])
                if other is not None and got[1] in other.funcs:
                    return self._returns(other, other.funcs[got[1]], e)
            if f.id == "open":
                return P.unk("open(...)", w)
        return self._fallback(e)

    def _returns(self, m: _Mod, fn, call: ast.Call) -> list[P.Part]:
        """A function of the repository that returns text: its return, with the call's arguments in place of its parameters."""
        if self.depth >= MAX_DEPTH:
            return P.unk(f"{fn.name}()", self.m.where(call))
        names = [a.arg for a in fn.args.posonlyargs + fn.args.args if a.arg not in ("self", "cls")]
        bind: dict = {}
        for name, a in zip(names, call.args):
            bind[name] = self.text(a)
        for k in call.keywords:
            if k.arg:
                bind[k.arg] = self.text(k.value)
        defaults = fn.args.defaults
        for name, d in zip(names[len(names) - len(defaults):], defaults):
            bind.setdefault(name, Render(m, None, 10**9, {}, self.depth + 1, self.work).text(d))
        for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
            if d is not None:
                bind.setdefault(a.arg, Render(m, None, 10**9, {}, self.depth + 1, self.work).text(d))
        rets = [r for r in _walk(fn) if isinstance(r, ast.Return) and r.value is not None and m.func_of(r) is fn]
        tried = [r for r in rets if not any(isinstance(a, ast.ExceptHandler) for a in m.chain(r))]
        rets = tried or rets        # a value returned when the work failed (`except: return "{}"`) does not stand for it
        if not rets:
            return P.unk(f"{fn.name}()", self.m.where(call))
        r = Render(m, fn, 10**9, bind, self.depth + 1, self.work)
        got = []
        for ret in rets:
            r.at = ret.lineno
            got.append(r.text(ret.value))
        self.used |= {k for k, v in bind.items() if any(p.kind == P.VAR for p in v)} & self.params
        if len(got) == 1:
            return got[0]
        # several returns: the one with the most text written in the code stands for the function (the heaviest prompt
        # it sends); a choice that changes per call is a later part, not this prefix
        return max(got, key=lambda g: len(P.text_of(g)))

    def _items(self, name: str) -> list[list[P.Part]] | None:
        """The items of a local list built in the function (`parts = [...]; parts.append(x)`), in order; a loop's
        items are one changing item."""
        writes = self._writes(name)
        if not writes:
            return None
        items: list[list[P.Part]] = []
        for verb, st, val in writes:
            if _in_loop(self.m, st, self.fn):
                items.append(P.var(f"{name} (built in a loop)", self.m.where(st)))
                continue
            if verb == "set":
                items = [self.text(x) for x in val.elts] if isinstance(val, (ast.List, ast.Tuple)) else [self.text(val)]
            elif verb == "append":
                items.append(self.text(val))
            elif verb in ("extend", "add"):
                items += [self.text(x) for x in val.elts] if isinstance(val, (ast.List, ast.Tuple)) else [self.text(val)]
            elif verb == "insert":
                items.insert(0, self.text(val))
        return items

    def json_of(self, e) -> list[P.Part]:
        """A dict or list literal sent as JSON (tools, a schema): fixed when every leaf is."""
        w = self.m.where(e)
        done = e.__dict__.get("_json")       # the literal's JSON text, kept on the node: a named constant is read at every use
        if done is None:
            try:
                import json
                done = e._json = json.dumps(ast.literal_eval(e))
            except (ValueError, SyntaxError, TypeError, RecursionError):
                done = e._json = False
        if done is not False:
            return P.lit(done, w)
        leaves, named = [], []
        for v in (e.values if isinstance(e, ast.Dict) else getattr(e, "elts", [])):
            got = self.text(v)
            leaves += got
            if isinstance(v, (ast.Name, ast.Attribute)):
                named += got        # a constant named in the object (`{"tools": TOOLS}`) is sent as its text
            elif isinstance(v, (ast.Dict, ast.List, ast.Tuple)):
                named += got[1:]    # the constants a nested object names
        if P.static(leaves):
            return P.lit(ast.unparse(e), w) + named
        return P.var(ast.unparse(e)[:80], w)

    def _path(self, e) -> str | None:
        """The text of a prompt file read by a fixed path (`Path(__file__).parent / "x.md"`, `open("prompts/x.txt")`)."""
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "open" and e.args:
            e = e.args[0]
        bits = [n.value for n in _walk(e) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        if not bits:
            if isinstance(e, ast.Name):
                for verb, _st, val in self._writes(e.id):
                    if verb == "set":
                        return self._path(val)
            return None
        rel = "/".join(b.strip("/") for b in bits if b not in (".", ""))
        here = (self.m.repo.root / self.m.rel).parent
        for base in (here, here.parent, self.m.repo.root):
            p = (base / rel)
            try:
                p = p.resolve()
                if p.is_file() and str(p).startswith(str(self.m.repo.root.resolve())) and p.stat().st_size < 1_000_000:
                    return read_text(p) or None
            except OSError:
                continue
        return None

    def _find_file(self, name: str) -> str | None:
        root = self.m.repo.root
        hits = [p for p in root.rglob(Path(name).name) if p.is_file() and "node_modules" not in p.parts and ".git" not in p.parts][:3]
        hits = [p for p in hits if str(p).endswith(name)]
        if len(hits) == 1 and hits[0].stat().st_size < 1_000_000:
            return read_text(hits[0]) or None
        return None

    # --- messages -------------------------------------------------------------------------------------------------
    def messages(self, e, default_role: str = "user") -> list[P.Message]:
        w = self.m.where(e) if e is not None else ""
        if e is None:
            return []
        if isinstance(e, (ast.List, ast.Tuple)):
            out = []
            for x in e.elts:
                out += self.messages(x.value, "history") if isinstance(x, ast.Starred) else self._one(x, default_role)
            return out
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            return self.messages(e.left) + self.messages(e.right)
        if isinstance(e, ast.Name):
            if e.id in self.bind_msgs:
                return list(self.bind_msgs[e.id])
            if e.id in self.bind:
                return [P.Message("history", self.bind[e.id])]
            items = self._msg_items(e.id)
            if items is not None:
                return items
            if e.id in self.params:
                self.used.add(e.id)
                return [P.Message("history", P.var(e.id, w))]
        if isinstance(e, ast.Constant) and isinstance(e.value, str):
            return [P.Message(default_role, P.lit(e.value, w))]
        if isinstance(e, (ast.JoinedStr, ast.BinOp)):
            return [P.Message(default_role, self.text(e))]
        if isinstance(e, (ast.ListComp, ast.GeneratorExp)):
            return [P.Message("history", P.var(ast.unparse(e)[:80], w))]
        if isinstance(e, ast.Call) and len(e.args) == 1 and not e.keywords and not isinstance(e.args[0], ast.Starred) and \
                COPY.match(ast.unparse(e.func)):
            return self.messages(e.args[0], default_role)      # `list(messages)`, `copy.deepcopy(messages)`: the same list
        passed = self._passed(e) if isinstance(e, ast.Call) and not (isinstance(e.func, ast.Name) and e.func.id in MSG_CLASSES) else None
        if passed:
            return passed
        got = self.text(e)
        return [P.Message("history" if not P.static(got) else default_role, got)]

    def _msg_items(self, name: str) -> list[P.Message] | None:
        writes = self._writes(name)
        if not writes:
            return None
        out: list[P.Message] = []
        for verb, st, val in writes:
            if verb in ("set", "first") and _in_loop(self.m, st, self.fn) and \
                    not any(isinstance(x, ast.Name) and x.id == name for x in _walk(val)):
                out = self._before(st, self.messages, val) if verb == "set" else \
                    self._before(st, self._passed, val) or [P.Message("history", P.var(name, self.m.where(st)))]
                continue        # set again on each turn from other values: what it is set to
            if _in_loop(self.m, st, self.fn):
                out.append(P.Message("history", P.var(f"{name} (built in a loop)", self.m.where(st))))
                continue
            if verb == "first":
                out = self._before(st, self._passed, val) or [P.Message("history", P.var(name, self.m.where(st)))]
            elif verb == "set":
                out = self._before(st, self.messages, val)
            elif verb == "append":
                out += self._before(st, self._one, val, "user")
            elif verb in ("extend", "add"):
                out += self._before(st, self.messages, val)
            elif verb == "insert":
                out = self._before(st, self._one, val, "user") + out
        return out

    def _passed(self, call) -> list[P.Message] | None:
        """A message list handed through a helper (trimmed, compacted, copied: `out = prepare(conv)`): the list it is
        handed, when that reads as messages with a head (a system or developer message), in the order given."""
        if not isinstance(call, ast.Call) or not call.args or isinstance(call.args[0], ast.Starred):
            return None
        got = self.messages(call.args[0])
        return got if any(m.head for m in got) else None

    def _one(self, e, default_role: str) -> list[P.Message]:
        w = self.m.where(e)
        if isinstance(e, ast.Dict):
            d = {k.value: v for k, v in zip(e.keys, e.values) if isinstance(k, ast.Constant)}
            role = d.get("role")
            role = role.value if isinstance(role, ast.Constant) and isinstance(role.value, str) else default_role
            content = d.get("content", d.get("parts"))
            if content is None:
                return [P.Message(role, P.unk(ast.unparse(e)[:80], w))]
            if isinstance(content, (ast.List, ast.Tuple)):
                parts: list[P.Part] = []
                for c in content.elts:
                    if isinstance(c, ast.Dict):
                        cd = {k.value: v for k, v in zip(c.keys, c.values) if isinstance(k, ast.Constant)}
                        parts += self.text(cd["text"]) if "text" in cd else P.var("image or file part", w)
                    else:
                        parts += self.text(c)
                return [P.Message(role, parts)]
            return [P.Message(role, self.text(content))]
        if isinstance(e, ast.Tuple) and len(e.elts) == 2 and isinstance(e.elts[0], ast.Constant) and e.elts[0].value in LC_ROLES:
            role = LC_ROLES[e.elts[0].value]     # LangChain's ("system", text) / ("human", text) / ("placeholder", "{history}")
            return [P.Message(role, P.var(ast.unparse(e.elts[1])[:80], w) if role == "history" else self.text(e.elts[1]))]
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "MessagesPlaceholder":
            return [P.Message("history", P.var(ast.unparse(e)[:80], w))]
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in MSG_CLASSES:
            arg = e.args[0] if e.args else next((k.value for k in e.keywords if k.arg == "content"), None)
            role = MSG_CLASSES[e.func.id]
            rk = _kw(e).get("role")       # LlamaIndex `ChatMessage(role=MessageRole.SYSTEM, content=..)`, or role="system"
            rt = (rk.attr if isinstance(rk, ast.Attribute) else rk.value if isinstance(rk, ast.Constant) and isinstance(rk.value, str) else "").lower()
            role = {"system": "system", "developer": "developer", "user": "user", "assistant": "assistant"}.get(rt, role)
            return [P.Message(role, self.text(arg) if arg is not None else P.unk("message", w))]
        if isinstance(e, ast.Name) and self._writes(e.id):
            got = self._writes(e.id)
            if len(got) == 1 and got[0][0] == "set" and isinstance(got[0][2], ast.Dict):
                return self._one(got[0][2], default_role)
        if isinstance(e, ast.Starred):
            return [P.Message("history", P.var(ast.unparse(e)[:80], w))]
        got = self.text(e)
        return [P.Message("history" if not P.static(got) else default_role, got)]


def _kw(call: ast.Call) -> dict:
    return {k.arg: k.value for k in call.keywords if k.arg}


# A function of the repository named for building a request's body or arguments (`_build_payload`, `request_kwargs`).
BUILDER = re.compile(r"(?i)(payload|body|request|params|kwargs|args|options)\w*$")
# A dict field read from another function (a sibling method that builds the payload): the Render it is read in.
FOREIGN: dict = {}


def _key_sets(fn) -> dict:
    """Every `name["key"] = value` of a function, by name, in the order its nodes are walked: built once per function."""
    got = fn.__dict__.get("_key_sets")
    if got is None:
        got = fn._key_sets = {}
        for n in _walk(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Subscript):
                t = n.targets[0]
                if isinstance(t.value, ast.Name) and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str):
                    got.setdefault(t.value.id, []).append((n.lineno, t.slice.value, n.value))
    return got


def _dict_fields(r: Render, e) -> dict:
    """The keys of a request dict (`json=payload`): a dict literal, or a local built as one and then set key by key."""
    if isinstance(e, ast.Call) and (ast.unparse(e.func).split(".")[-1][:1].isupper() or ast.unparse(e.func) == "dict"):
        out = _kw(e)        # `dict(...)`, `types.GenerateContentConfig(max_output_tokens=...)`
        for k in e.keywords:
            if k.arg is None:
                out.update(_dict_fields(r, k.value))
        return out
    if isinstance(e, ast.IfExp):        # `{"thinking": t} if t else {}`: the keys either branch sends
        return {**_dict_fields(r, e.orelse), **_dict_fields(r, e.body)}
    if isinstance(e, ast.Dict):
        out = {}
        for k, v in zip(e.keys, e.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                out[k.value] = v
            elif k is None:
                out.update(_dict_fields(r, v))
        return out
    if isinstance(e, ast.Await):
        e = e.value
    if isinstance(e, ast.Call) and r.depth <= 2 and BUILDER.search(ast.unparse(e.func).split(".")[-1]):
        got = _repo_def(r.m, e.func)      # `await self._build_payload(prompt)`: the dict a builder of the repository returns
        if got is not None:
            hm, hfn = got
            rets = [n.value for n in _walk(hfn) if isinstance(n, ast.Return) and n.value is not None]
            if len(rets) == 1:
                ret = rets[0]
                cls = hm.class_of(hfn)
                if isinstance(ret, ast.Attribute) and isinstance(ret.value, ast.Name) and ret.value.id == "self" and cls is not None:
                    sets = [a for a in _walk(cls) if isinstance(a, ast.Assign) and any(isinstance(t, ast.Attribute) and isinstance(
                        t.value, ast.Name) and t.value.id == "self" and t.attr == ret.attr for t in a.targets)]
                    if len(sets) == 1:      # `return self.generation_config`, set once in the class
                        ret, hfn = sets[0].value, hm.func_of(sets[0]) or hfn
                sub = Render(hm, hfn, ret.lineno, depth=r.depth + 1, work=r.work)
                out = _dict_fields(sub, ret)
                for v in out.values():
                    FOREIGN[id(v)] = sub        # read in the method that wrote it, not in the caller
                return out
        return {}
    if isinstance(e, ast.Name) and r.fn is not None:
        out: dict = {}
        busy = r.work.setdefault("dict_busy", set())
        if (id(r.fn), e.id) in busy:        # `kw = kw if c else {...}`: written from itself
            return out
        busy.add((id(r.fn), e.id))
        try:
            for verb, st, val in r._writes(e.id):
                if verb == "set":
                    out = _dict_fields(r, _unser(val))
        finally:
            busy.discard((id(r.fn), e.id))
        for line, key, val in _key_sets(r.fn).get(e.id, ()):
            if line < r.at:
                out[key] = val
        return out
    return {}


def _choice_free(r: "Render", e) -> bool:
    """`tool_choice="auto"` (or "none", or a parameter whose default is one of them): no tool call is forced."""
    if isinstance(e, ast.Name) and r.fn is not None and e.id in r.params and e.id not in r.bind:
        d = _param_default(r.fn, e.id)
        e = d if d is not None else e
    t = P.text_of(r.text(e)) if isinstance(e, (ast.Constant, ast.Name)) else ""
    return t.strip().strip("'\"") in ("auto", "none")


def _think_off(m: _Mod, e) -> bool:
    """A thinking option that turns thinking off: written so, or picked from a table whose every entry does (`OFF[model]`)."""
    if THINK_OFF.search(ast.unparse(e)):
        return True
    init = _init_set(m, e)
    if init is not None and init[1].value is not e:      # `self._thinking`, set once in __init__ from a table
        return _think_off(m, init[1].value)
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "get" and e.args:
        e = ast.Subscript(value=e.func.value, slice=e.args[0])      # `TABLE.get(model)`: as `TABLE[model]`
    if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name):
        d = m.consts.get(e.value.id)
        if d is None and m.imported(e.value.id):
            got = m.imported(e.value.id)
            other = m.repo.mod(got[0])
            d = other.consts.get(got[1]) if other is not None and got[1] else None
        vals = d.values if isinstance(d, ast.Dict) else []
        return bool(vals) and all(THINK_OFF.search(ast.unparse(v)) for v in vals)
    return False


def _model_of(r: Render, e) -> str:
    """The model a request names: its text when written in the code; for a configured model, the code's default (a
    parameter's default, `config.get("model", "x")`, `model or DEFAULT`, the first of a fixed list it falls back along)."""
    r.work["defaults"] = True
    try:
        parts = r.text(e)
    finally:
        r.work.pop("defaults", None)
    return P.text_of(parts) if parts and P.static(parts) else ""


def _int(r: Render, e) -> int | None:
    init = _init_set(r.m, e)
    if init is not None:        # `self.max_tokens`, set in __init__ from a parameter with a default
        return _int(Render(r.m, init[0], init[1].lineno), init[1].value)
    if isinstance(e, ast.IfExp):         # a limit chosen per call: the larger one (if even it is small, both are)
        both = [_int(r, e.body), _int(r, e.orelse)]
        return max(both) if None not in both else None
    if isinstance(e, ast.Constant) and isinstance(e.value, int) and not isinstance(e.value, bool):
        return e.value
    if isinstance(e, ast.Name):
        if e.id in r.bind and P.static(r.bind[e.id]) and P.text_of(r.bind[e.id]).isdigit():
            return int(P.text_of(r.bind[e.id]))
        if e.id in r.m.consts:
            return _int(Render(r.m, None, 10**9), r.m.consts[e.id])
        sets = r._writes(e.id) if e.id not in r.params else []
        if len(sets) == 1 and sets[0][0] == "set":       # `cap = 4000` above the call
            return _int(r, sets[0][2])
        if r.fn is not None:
            names = [a.arg for a in r.fn.args.posonlyargs + r.fn.args.args]
            defaults = r.fn.args.defaults
            for name, d in zip(names[len(names) - len(defaults):], defaults):
                if name == e.id:
                    return _int(r, d)
            for a, d in zip(r.fn.args.kwonlyargs, r.fn.args.kw_defaults):
                if a.arg == e.id and d is not None:
                    return _int(r, d)
    if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id not in ("self", "cls"):
        got = r.text(e)         # `llm_client.MAX_TOKENS`: a constant of an imported module
        return int(P.text_of(got)) if P.static(got) and P.text_of(got).isdigit() else None
    return None


def _api(m: _Mod, call: ast.Call) -> tuple[str, str]:
    """(api, how) of a call that sends a model request, else ('', '')."""
    f = call.func
    if _serialises(call) and any(isinstance(a, ast.Call) for a in _up_to_stmt(m, call)):
        return "", ""           # `json.dumps(payload)` handed to the call that sends it: that call is the site
    dotted = m.al.resolve(f)
    if dotted in FUNCS:
        return FUNCS[dotted], "sdk"
    chain = _chain(f)
    kws = set(_kw(call))
    for k, api in CHAINS.items():
        if tuple(chain[-len(k):]) == k and (kws & NEEDS or any(isinstance(k2.value, ast.Name) for k2 in call.keywords if k2.arg is None)):
            if k[0].startswith("converse") and "bedrock" not in m.src:
                continue
            if _not_a_request(Render(m, m.func_of(call), call.lineno), call):
                return "", ""
            return api, "sdk"
    if chain[-3:-1] == ["threads", "runs"] and chain[-1] in RUNS and kws & {"assistant_id", "tool_outputs"}:
        return "openai_responses", "sdk"        # OpenAI Assistants: a run on a thread (`beta.threads.runs.create_and_poll(..)`)
    if chain[-1:] in (["generate_content"], ["generate_content_async"]) and call.args and LEGACY_GEMINI.search(m.src):
        return "gemini", "sdk"      # google.generativeai's `GenerativeModel(...).generate_content[_async](contents, ...)`
    sdkf = _passed_sdk(m, call)
    if sdkf is not None and (kws & NEEDS or any(k2.arg is None for k2 in call.keywords)):
        if _not_a_request(Render(m, m.func_of(call), call.lineno), call):
            return "", ""
        return sdkf[1], "sdk"       # `retry(client.messages.create, model=..., messages=...)`: the arguments are the request
    if isinstance(f, ast.Attribute) and f.attr in ("chat",) and "messages" in kws and "model" in kws:
        return "openai_chat", "sdk"      # ollama.Client().chat(model=..., messages=...)
    if isinstance(f, ast.Attribute) and f.attr == "chat" and "ollama" in m.src and any(k.arg is None for k in call.keywords):
        r = Render(m, m.func_of(call), call.lineno)     # ollama `client.chat(**kwargs)`, kwargs a dict of model and messages
        got = set(kws)
        for k in call.keywords:
            if k.arg is None:
                got |= set(_dict_fields(r, k.value))
        if {"model", "messages"} <= got:
            return "openai_chat", "sdk"
    held = _held_sdk(m, call)
    if held and (kws & NEEDS or any(k2.arg is None for k2 in call.keywords)):
        return held, "sdk"      # `method = client.beta.messages.stream if b else client.messages.stream; method(**params)`
    # any other call: an argument written as a model API's URL, or a payload serialised for HTTP that is shaped like a model
    # request (`urllib.request.Request(url, data=json.dumps(body).encode())`, `client.request("POST", path, json=payload)`,
    # a helper of the repository that posts)
    if _is_get(call):
        return "", ""           # a GET sends no request body: it reads something back, it does not ask a model
    par = m.parents.get(call)
    if isinstance(par, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and call in par.decorator_list:
        return "", ""           # `@app.post("/api/chat")`: the program's own route, which serves requests rather than sends them
    r = None
    if not HTTPISH.search(ast.unparse(f)) and (call.args or call.keywords):
        # every URL rule below needs a function named like a send or a request body: a call with neither is no model
        # request, and reading each of its arguments as text (through the repository's functions) is the slow part
        if _payload(Render(m, m.func_of(call), call.lineno), call) is None:
            return "", ""
    urlish = [a for a in list(call.args) + [k.value for k in call.keywords if k.arg in ("url", "path", "endpoint", None)]
              if isinstance(a, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Name, ast.Attribute, ast.Call))]
    for a in urlish:
        r = r or Render(m, m.func_of(call), call.lineno)
        if isinstance(a, ast.Call) and not (isinstance(a.func, ast.Attribute) and a.func.attr in ("format", "get")):
            continue
        txt = (P.text_of(r.text(a)) if not isinstance(a, (ast.Call,)) and (not isinstance(a, ast.Name) or a.id not in ("self",)) else "") \
            + " " + ast.unparse(a) + " " + " ".join(_held_urls(r, a))
        for rx, api in ENDPOINTS:
            if rx.search(txt) and (_payload(r, call) is not None or HTTPISH.search(ast.unparse(f))):
                return api, "http"
        if OLLAMA_GENERATE.search(txt) and HTTPISH.search(ast.unparse(f)) and _payload(r, call) is not None and \
                {"model", "prompt"} <= set(_dict_fields(r, _payload(r, call))):
            return "openai_chat", "http"        # Ollama's `/api/generate` (an app's own route of that name sends no model)
        if RESPONSES_TAIL.search(txt) and HTTPISH.search(ast.unparse(f)) and _responses_body(m, call, r):
            return "openai_responses", "http"       # `client.post("/responses", json=req.model_dump())` on a base URL
        if EMBED_URL.search(txt) and HTTPISH.search(ast.unparse(f)) and _payload(r, call) is not None and \
                {"input", "prompt"} & set(_dict_fields(r, _payload(r, call))):
            return "embeddings", "http"     # an OpenAI-compatible `/embeddings` (or Ollama `/api/embed`) POST: no text reply
    if call.args or call.keywords:
        r = r or Render(m, m.func_of(call), call.lineno)
        body = _payload(r, call)
        if body is not None:
            keys = set(_dict_fields(r, body))
            api = _shape(keys)
            if api and not _keeps(m, call):
                return api, "http"
    return "", ""


RAW = {"with_raw_response", "with_streaming_response"}       # `client.chat.completions.with_raw_response.create(...)`


def _chain(f) -> list[str]:
    """The attribute names a call's function is made of (`client.chat.completions.create` -> chat, completions, create),
    without the SDK's raw-response accessors."""
    chain = []
    while isinstance(f, ast.Attribute):
        if f.attr not in RAW:
            chain.append(f.attr)
        f = f.value
    chain.reverse()
    return chain


def _not_a_request(r: "Render", call: ast.Call) -> bool:
    """Keyword arguments handed on as `**params` whose dict is read and holds no model-request field (Twilio's
    `client.messages.create(**{"to": .., "body": ..})` shares Anthropic's method name)."""
    if set(_kw(call)) & NEEDS:
        return False
    stars = [k.value for k in call.keywords if k.arg is None]
    if any(_opaque_dict(r, v) for v in stars):
        return False        # `request = dict(kwargs)` then filtered: the fields are the callers', not read here
    got = [set(_dict_fields(r, v)) for v in stars]
    return bool(stars) and all(got) and not any(g & (NEEDS | {"modelId"}) for g in got)


def _opaque_dict(r: "Render", v) -> bool:
    """A dict copied from the function's `**kwargs` (`dict(kwargs)`, `{k: v for k, v in kwargs.items() ..}`)."""
    if not isinstance(v, ast.Name) or r.fn is None or r.fn.args.kwarg is None:
        return False
    kw = r.fn.args.kwarg.arg
    for verb, st, val in r._writes(v.id):
        if verb == "set" and kw in {n.id for n in _walk(val) if isinstance(n, ast.Name)} and \
                isinstance(val, (ast.Call, ast.DictComp, ast.Name)):
            return True
    return False


def _held_urls(r: "Render", a) -> list[str]:
    """The texts a URL held in an object can be: `self.endpoint["base_url"].format(..)`, `self.api_url`, read from the
    class's own code (a dict entry of that key, `self.X = ..`, a class attribute `X = ..`), its subclasses' and bases' in
    the same file too (`super().__init__(endpoint={"base_url": URL})`)."""
    cls = r.m.class_of(a) if r.fn is not None else None
    if cls is None:
        return []
    exprs = [a]
    if isinstance(a, ast.Name):
        exprs += [val for verb, st, val in r._writes(a.id) if verb == "set"]
    keys, attrs = set(), set()
    for e in exprs:
        for n in _walk(e):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in ("self", "cls"):
                attrs.add(n.attr)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args \
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                keys.add(n.args[0].value)
            elif isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
                keys.add(n.slice.value)
    if not keys and not attrs:
        return []
    names = {cls.name} | {b.id for b in cls.bases if isinstance(b, ast.Name)}
    family = [c for c in r.m.classes.values() if c.name in names or any(isinstance(b, ast.Name) and b.id == cls.name for b in c.bases)]
    out = []
    for c in family:
        for n in _walk(c):
            vals = []
            if isinstance(n, ast.Dict):
                vals = [v for k, v in zip(n.keys, n.values) if isinstance(k, ast.Constant) and k.value in keys]
            elif isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
                ts = n.targets if isinstance(n, ast.Assign) else [n.target]
                if any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and t.attr in attrs
                       or isinstance(t, ast.Name) and t.id in attrs and r.m.parents.get(n) is c for t in ts):
                    vals = [n.value]
            for v in vals[:4]:
                for x in ([v.values[-1]] if isinstance(v, ast.BoolOp) else []) + [v]:
                    try:
                        out.append(P.text_of(Render(r.m, r.m.func_of(x), x.lineno, depth=r.depth + 1, work=r.work).text(x)))
                    except RecursionError:
                        pass
                    out.append(ast.unparse(x))
            if len(out) > 40:
                return out
    return out


def _is_get(call: ast.Call) -> bool:
    """`requests.get(url)`, `client.get(path)`, `client.request("GET", path)`, `Request(url, method="GET")`."""
    f = call.func
    if isinstance(f, ast.Attribute) and f.attr == "get" and call.args and not isinstance(call.args[0], ast.Starred):
        return isinstance(call.args[0], (ast.Constant, ast.JoinedStr, ast.BinOp)) and not isinstance(getattr(call.args[0], "value", ""), int) \
            or any(k.arg in ("params", "headers", "timeout") for k in call.keywords)
    method = next((k.value for k in call.keywords if k.arg == "method"), call.args[0] if call.args else None)
    return isinstance(method, ast.Constant) and isinstance(method.value, str) and method.value.upper() == "GET"


def _chain_api(m: _Mod, f) -> str:
    """The API an SDK method names (`client.messages.create`, `litellm.completion`), not called; '' otherwise."""
    if not isinstance(f, ast.Attribute):
        return ""
    if m.al.resolve(f) in FUNCS:
        return FUNCS[m.al.resolve(f)]
    chain = _chain(f)
    return next((api for k, api in CHAINS.items() if tuple(chain[-len(k):]) == k), "")


def _passed_sdk(m: _Mod, call: ast.Call):
    """An SDK method handed as a callable to a helper that calls it with the other arguments (`self._call(self.client.messages.
    create, **kwargs)`, `retry(client.chat.completions.create, model=..., messages=...)`, `asyncio.to_thread(...)`):
    (the method, its api); None otherwise. `functools.partial(client.converse, **kwargs)` binds the whole request for a
    later call (an executor runs it): the bound arguments are the request."""
    if not call.args:
        return None
    for a in call.args[:2]:
        api = _chain_api(m, a)
        if api:
            return a, api
    return None


def _held_sdk(m: _Mod, call: ast.Call) -> str:
    """The API of an SDK method held in a local and called through it (`method = client.messages.stream; method(**p)`, one of
    two picked by a condition), or ''."""
    if not isinstance(call.func, ast.Name):
        return ""
    fn = m.func_of(call)
    if fn is None:
        return ""
    vals = [w[2] for w in _write_index(m, fn).get(call.func.id, ()) if w[0] == "set" and w[1].lineno <= call.lineno]
    if not vals:
        return ""
    v = vals[-1]
    apis = {_chain_api(m, x) for x in ([v.body, v.orelse] if isinstance(v, ast.IfExp) else [v])}
    return apis.pop() if len(apis) == 1 else ""


def _sdk_func(m: _Mod, call: ast.Call):
    """The SDK method a request calls: the call's own function, or the one handed to a helper."""
    got = _passed_sdk(m, call) if isinstance(call, ast.Call) else None
    return got[0] if got is not None else call.func


def _keeps(m: _Mod, call: ast.Call, depth: int = 0) -> bool:
    """A function of the repository handed a payload that it does not send, not even through another function of the
    repository (a test-case writer, a serialiser, a logger): the payload is data, not a request."""
    got = _repo_def(m, call.func)
    if got is None or depth > 2:
        return False
    hm, hfn = got
    for n in _walk(hfn):
        if isinstance(n, ast.Call) and (SEND.search(ast.unparse(n.func)) or HTTPISH.search(ast.unparse(n.func)) or _api_name(hm, n)):
            return False
        if isinstance(n, ast.Call) and n is not call and _repo_def(hm, n.func) is not None and not _keeps(hm, n, depth + 1):
            return False
    return True


def _api_name(m: _Mod, call: ast.Call) -> bool:
    """A call into a model SDK (its chain or function name), without reading its arguments."""
    chain = _chain(call.func)
    return m.al.resolve(call.func) in FUNCS or any(tuple(chain[-len(k):]) == k for k in CHAINS)


def _serialises(call: ast.Call) -> bool:
    f = call.func
    return ast.unparse(f) in ("json.dumps", "orjson.dumps", "ujson.dumps", "dumps") or isinstance(f, ast.Attribute) and f.attr == "encode"


def _up_to_stmt(m: _Mod, n):
    for a in m.chain(n):
        if isinstance(a, ast.stmt):
            return
        yield a


SEND = re.compile(r"(?i)(^|\.)(urlopen|send|request|fetch|post|stream|a?send_request)$|\.open$")


def _sends_of(m: _Mod, fn, call: ast.Call) -> list:
    """A request object built and sent later (`req = urllib.request.Request(url, data=...)`, then `urlopen(req)`,
    `client.send(req)`): the calls that send it, each a site of its own; [] when the call sends by itself."""
    st = _stmt_of(m, call)
    if fn is None or not (isinstance(st, ast.Assign) and st.value is call and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)):
        return []
    name = st.targets[0].id
    return sorted((n for n in _walk(fn) if isinstance(n, ast.Call) and n.lineno > call.lineno and SEND.search(ast.unparse(n.func))
                   and any(isinstance(a, ast.Name) and a.id == name for a in n.args)), key=lambda n: n.lineno)


def _helper_send(m: _Mod, call: ast.Call):
    """A function of the repository that a request payload is handed to and that sends it (`http_json("POST", url,
    payload=body)`, `self.request("chat", body)`): (module, function, the call inside it that sends)."""
    got = _repo_def(m, call.func) or _unique_method(m, call.func)
    if got is None:
        return None
    hm, hfn = got
    sends = sorted((n for n in _walk(hfn) if isinstance(n, ast.Call) and SEND.search(ast.unparse(n.func))
                    and not (isinstance(n.func, ast.Attribute) and n.func.attr == "Request")), key=lambda n: n.lineno)
    return (hm, hfn, sends[0]) if sends else None


HTTPISH = re.compile(r"(?i)(post|request|fetch|urlopen|send|stream|call_api|http)\w*$")


def _unique_method(m: _Mod, f):
    """(module, method) for `self.handler.post_json(..)` / `client.post_json(..)`: a method the receiver's type would say,
    taken by name when the repository defines that name once outside tests (common names like `post` never resolve)."""
    if not (isinstance(f, ast.Attribute) and isinstance(f.value, (ast.Attribute, ast.Name))) or len(f.attr) < 6 or "_" not in f.attr.strip("_"):
        return None
    from ...discover.base import is_test_path
    if is_test_path(m.rel):
        return None             # a test's call of the method: set aside anyway, and tests call product methods by the hundred
    repo = m.repo
    if not hasattr(repo, "_meth_ix"):
        ix: dict = {}
        for rel in repo.files:
            if is_test_path(rel):
                continue
            for name in re.findall(r"^[ \t]+(?:async\s+)?def\s+(\w+)\s*\(\s*self\b", read_text(repo.root / rel) or "", re.M):
                ix.setdefault(name, []).append(rel)
        repo._meth_ix = ix
    hits = repo._meth_ix.get(f.attr) or []
    if len(hits) != 1:
        return None
    hm = repo.mod(hits[0])
    if hm is None:
        return None
    fn = next((n for n in _walk(hm.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == f.attr), None)
    return (hm, fn) if fn is not None else None


def _unser(e):
    """`json.dumps(x).encode()` -> x; `json.dumps(x)` -> x; anything else as it is."""
    for _ in range(3):
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "encode" and not e.args[1:]:
            e = e.func.value
        elif isinstance(e, ast.Call) and re.fullmatch(r"(?:_?\w*json\.)?dumps", ast.unparse(e.func)) and e.args:
            e = e.args[0]
        else:
            break
    return e


def _shape(keys: set) -> str:
    """The API a payload's keys belong to ('' when they are not a model request)."""
    if "messages" in keys and ({"model", "max_tokens", "max_completion_tokens", "temperature", "stream"} & keys):
        return "anthropic" if "system" in keys else "openai_chat"     # a top-level system prompt is Anthropic's shape
    if "contents" in keys and ({"generationConfig", "generation_config", "systemInstruction", "system_instruction", "safetySettings"} & keys or len(keys) <= 3):
        return "gemini"
    if "input" in keys and "model" in keys and ({"instructions", "max_output_tokens", "reasoning", "text"} & keys):
        return "openai_responses"
    return ""


OLLAMA_GENERATE = re.compile(r"/api/generate(?![\w/-])")
EMBED_URL = re.compile(r"/embeddings(?![\w/-])|/api/embed(?:dings)?(?![\w/-])")
# The Responses API's path on a base URL from settings (`"/responses"`, `f"{base}/responses"`): an app's own route can end
# the same way, so the body must be shaped like a Responses request or typed as one.
RESPONSES_TAIL = re.compile(r"(?:^|[}\s'\"])/?responses['\"]?(?:\s|$)|\}/responses\b|^/responses\b")
RESPONSES_TYPE = re.compile(r"Responses?\w*Request|ResponseCreate\w*Param")


def _responses_body(m: _Mod, call: ast.Call, r: "Render") -> bool:
    body = _payload(r, call)
    if body is None:
        return False
    if _shape(set(_dict_fields(r, body))) == "openai_responses":
        return True
    root = body
    while isinstance(root, (ast.Call, ast.Attribute)):
        root = root.func if isinstance(root, ast.Call) else root.value
    fn = m.func_of(call)
    if isinstance(root, ast.Name) and isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for a in fn.args.args + fn.args.kwonlyargs:
            if a.arg == root.id and a.annotation is not None and RESPONSES_TYPE.search(ast.unparse(a.annotation)):
                return True
    return False


def _payload(r: "Render", call: ast.Call):
    """The request body a call sends: `json=`, `data=` / `content=` / `body=` serialised, or a serialised positional argument
    (None when there is none)."""
    kw = _kw(call)
    if "json" in kw:
        return kw["json"]
    for k in ("data", "content", "body"):
        if k in kw:
            got = _unser(kw[k])
            return got if got is not kw[k] or isinstance(got, (ast.Dict, ast.Name)) else None
    for a in call.args:
        got = _unser(a)
        if got is not a and isinstance(got, (ast.Dict, ast.Name, ast.Call)):
            return got
    for a in list(call.args) + [k.value for k in call.keywords if k.arg]:     # a helper of the repository handed the payload
        if isinstance(a, (ast.Dict, ast.Name)) and _shape(set(_dict_fields(r, a))):
            return a
    return None


SCHEMA_KEYS = ("response_format", "text_format", "response_model", "response_schema", "responseSchema", "response_json_schema",
               "format", "output_type", "schema", "text")
_PY_SCALAR = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "datetime": "string", "date": "string",
              "UUID": "string", "Decimal": "number", "EmailStr": "string", "HttpUrl": "string", "AnyUrl": "string"}


def _find_schema(x, depth: int = 0):
    if not isinstance(x, dict) or depth > 4:
        return None
    if isinstance(x.get("properties"), dict) or x.get("type") in ("object", "array"):
        return x
    for k in ("json_schema", "schema", "format"):
        got = _find_schema(x.get(k), depth + 1)
        if got is not None:
            return got
    return None


def _plain(m: _Mod, e, depth: int = 0):
    """A literal (a dict, a list, a constant, a pydantic class or type) as plain data / a JSON schema; None when not one."""
    if e is None or depth > 14:
        return None
    if isinstance(e, ast.Constant):
        return e.value
    if isinstance(e, ast.Dict):
        return {k.value: _plain(m, v, depth + 1) for k, v in zip(e.keys, e.values) if isinstance(k, ast.Constant)}
    if isinstance(e, (ast.List, ast.Tuple)):
        return [_plain(m, x, depth + 1) for x in e.elts]
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("model_json_schema", "schema"):
        return _plain(m, e.func.value, depth + 1)          # Model.model_json_schema()
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "dict":
        return {k.arg: _plain(m, k.value, depth + 1) for k in e.keywords if k.arg}
    if isinstance(e, ast.Name):
        if e.id in m.consts:
            return _plain(m, m.consts[e.id], depth + 1)
        if e.id in m.classes:
            return _class_schema(m, m.classes[e.id], depth + 1)
        got = m.imported(e.id)
        if got and got[1]:
            other = m.repo.mod(got[0])
            if other is not None:
                return _plain(other, ast.Name(id=got[1]), depth + 1)
    return None


def _class_schema(m: _Mod, cls: ast.ClassDef, depth: int):
    props = {}
    for st in cls.body:
        if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
            props[st.target.id] = _type_schema(m, st.annotation, st.value, depth + 1)
    return {"type": "object", "properties": props} if props else None


def _type_schema(m: _Mod, ann, value, depth: int):
    """A field's annotation (and its `Field(max_length=...)`) as a JSON schema; None when not read."""
    cap = None
    if isinstance(value, ast.Call):
        for k in value.keywords:
            if k.arg in ("max_length", "max_items") and isinstance(k.value, ast.Constant) and isinstance(k.value.value, int):
                cap = k.value.value
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):        # X | None
        side = ann.left if not (isinstance(ann.left, ast.Constant) and ann.left.value is None) else ann.right
        return _type_schema(m, side, value, depth + 1)
    if isinstance(ann, ast.Name) and ann.id in _PY_SCALAR:
        t = _PY_SCALAR[ann.id]
        return {"type": t, **({"maxLength": cap} if cap and t == "string" else {})}
    if isinstance(ann, ast.Subscript):
        head = ann.value.attr if isinstance(ann.value, ast.Attribute) else getattr(ann.value, "id", "")
        inner = ann.slice
        if head == "Literal":
            return {"enum": [1]}
        if head in ("Optional", "Annotated"):
            first = inner.elts[0] if isinstance(inner, ast.Tuple) else inner
            return _type_schema(m, first, value, depth + 1)
        if head in ("list", "List", "Sequence", "set", "Set", "tuple", "Tuple"):
            first = inner.elts[0] if isinstance(inner, ast.Tuple) else inner
            return {"type": "array", "items": _type_schema(m, first, None, depth + 1), **({"maxItems": cap} if cap else {})}
        return None
    if isinstance(ann, ast.Name):
        got = _plain(m, ann, depth + 1)
        return got if isinstance(got, dict) else None
    return None


def _request(r: Render, m: _Mod, call: ast.Call, api: str, how: str) -> dict:
    kw = _kw(call)
    if how == "http":
        body = _payload(r, call)
        fields = _dict_fields(r, body) if body is not None else {}
    else:
        fields = dict(kw)
        for k in call.keywords:
            if k.arg is None:       # **params
                fields.update(_dict_fields(r, k.value))
        if api == "gemini" and "contents" not in fields and call.args and not _passed_sdk(m, call):
            fields["contents"] = call.args[0]       # google.generativeai: `model.generate_content(contents, ...)`
    sfn = _sdk_func(m, call)
    if isinstance(sfn, ast.Attribute) and sfn.attr in ("converse", "converse_stream"):
        # Bedrock Converse: `modelId`, `system=[{"text": ..}]`, `inferenceConfig={"maxTokens": ..}`, `toolConfig={"toolChoice": ..}`
        if "modelId" in fields:
            fields["model"] = fields["modelId"]
        inf = fields.get("inferenceConfig")
        for k2, v2 in (_dict_fields(FOREIGN.get(id(inf), r), inf) if inf is not None else {}).items():
            if k2 == "maxTokens":
                fields["max_tokens"] = v2
                if id(inf) in FOREIGN:
                    FOREIGN[id(v2)] = FOREIGN[id(inf)]
        tc = fields.pop("toolConfig", None)
        if tc is not None:
            fields["tool_choice" if "toolChoice" in ast.unparse(tc) else "tools"] = tc
        if sfn.attr == "converse_stream":
            fields["stream"] = ast.Constant(True)
    own: dict = {k: FOREIGN[id(v)] for k, v in fields.items() if id(v) in FOREIGN}     # a field read in another function's context
    cfg = fields.get("config") or fields.get("generation_config") or fields.get("generationConfig")
    if cfg is not None:
        held = getattr(r, "bind_ast", {}).get(cfg.id) if isinstance(cfg, ast.Name) else None
        cr, ce = held if held is not None else (r, cfg)
        sub = _kw(ce) if isinstance(ce, ast.Call) and not ast.unparse(ce.func).split(".")[-1][:1].isupper() else _dict_fields(cr, ce)
        for k, v in sub.items():
            if k not in fields:
                fields[k] = v
                own[k] = FOREIGN.get(id(v), cr)
    opts = fields.get("options")
    if opts is not None:
        for k, v in _dict_fields(r, opts).items():
            fields.setdefault(k, v)
    msgs: list[P.Message] = []
    tools = fields.get("tools") or fields.get("functions")
    if tools is not None:
        msgs.append(P.Message("tools", r.text(tools) if not isinstance(tools, (ast.List, ast.Dict)) else r.json_of(tools)))
    if api == "anthropic":
        if "system" in fields:
            s = fields["system"]
            msgs.append(P.Message("system", _blocks(r, s)))
        msgs += r.messages(fields.get("messages"))
    elif api == "gemini":
        sk = next((k for k in ("system_instruction", "systemInstruction") if fields.get(k) is not None), "")
        if sk:
            msgs.append(P.Message("system", _blocks(own.get(sk, r), fields[sk])))
        msgs += r.messages(fields["contents"] if "contents" in fields else fields.get("input"))     # `input`: the Interactions API
    elif api == "openai_responses":
        if "instructions" in fields:
            msgs.append(P.Message("system", r.text(fields["instructions"])))
        msgs += r.messages(fields.get("input"))
    else:
        if "system" in fields and isinstance(sfn, ast.Attribute) and sfn.attr.startswith("converse"):
            msgs.append(P.Message("system", _blocks(own.get("system", r), fields["system"])))
        msgs += r.messages(fields.get("messages"))
        if "messages" not in fields and "prompt" in fields and how == "http":     # Ollama /api/generate: `system` and `prompt`
            if "system" in fields:
                msgs.append(P.Message("system", own.get("system", r).text(fields["system"])))
            msgs.append(P.Message("user", own.get("prompt", r).text(fields["prompt"])))
    model = _model_of(own.get("model", r), fields["model"]) if "model" in fields else ""
    if not model and api == "gemini" and how == "http":      # REST: `.../models/gemini-2.5-flash:generateContent`
        for a in list(call.args[:1]) + [k.value for k in call.keywords if k.arg == "url"]:
            mm = GEMINI_URL_MODEL.search(P.text_of(r.text(a)) + " " + ast.unparse(a))
            model = mm.group(1) if mm else model
    cap_key = next((k for k in CAP_KEYS if k in fields), "")
    cap = _int(own.get(cap_key, r), fields[cap_key]) if cap_key else None
    given = {n.id for k in ("model", cap_key) if k and k in fields and k not in own for n in _walk(fields[k]) if isinstance(n, ast.Name)}
    if isinstance(cfg, ast.Name):
        given.add(cfg.id)       # a config object the caller hands in: its limit and options are the caller's
    r.knobs = given & r.params
    struct = [k for k in STRUCT_KEYS if k in fields and not (k == "tool_choice" and _choice_free(own.get(k, r), fields[k]))]
    if fields.get("output_config") is not None and re.search(r"\bformat\b", ast.unparse(fields["output_config"])):
        struct.append("output_config.format")      # Anthropic's JSON-schema output
    if fields.get("format") is not None and not re.fullmatch(r"\s*(None|False|''|\"\")?\s*", ast.unparse(fields["format"])):
        struct.append("format")                     # Ollama's JSON or JSON-schema output
    rk = next((k for k in ("response_mime_type", "responseMimeType") if fields.get(k) is not None), "")
    rmt = fields.get(rk) if rk else None
    if rmt is not None and "json" in P.text_of(own.get(rk, r).text(rmt)):
        struct.append("response_mime_type")
    fmt = fields.get("format")
    if fmt is not None and (not isinstance(fmt, ast.Constant) or fmt.value == "json"):
        struct.append("format")
    sf = _sdk_func(m, call)
    if isinstance(sf, ast.Attribute) and sf.attr == "parse":
        struct.append("parse")
    if "text" in fields and api == "openai_responses":
        struct.append("text")
    stream = isinstance(fields.get("stream"), ast.Constant) and fields["stream"].value is True or \
        (isinstance(sf, ast.Attribute) and sf.attr in ("stream", "generate_content_stream"))
    tkeys = [k for k in ("thinking", "reasoning_effort", "reasoning", "thinking_config", "thinkingConfig") if k in fields]
    thinking = [k for k in tkeys if not _think_off(m, fields[k])]
    cache_control = "cache_control" in ast.unparse(call) or any("cache_control" in ast.unparse(v) for v in fields.values())
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key), "structured": struct, "stream": stream,
            "thinking": thinking, "thinking_off": bool(tkeys) and not thinking, "cache_control": cache_control,
            "schema": next((g for k in SCHEMA_KEYS if k in fields for g in [_find_schema(_plain(m, fields[k]))] if g is not None), None),
            **({"provider": "aws-bedrock"} if isinstance(sfn, ast.Attribute) and sfn.attr.startswith("converse") else {})}


# --- Claude Agent SDK ----------------------------------------------------------------------------------------------------
# A request is `query(prompt=..., options=ClaudeAgentOptions(...))` of claude_agent_sdk (or the older claude_code_sdk), or
# `client.query(prompt)` on a `ClaudeSDKClient(options)`. The SDK runs the Claude Code CLI, which sends the request: the
# options say the model, the system prompt (`system_prompt`, or the CLI's own preset with text appended), thinking
# (`thinking`, `max_thinking_tokens`, `effort`), structured output (`output_format`) and the output limit, which the CLI
# takes from its environment (`env={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": ...}`). The CLI caches its prompts by itself.
AGENT_SDK = ("claude_agent_sdk", "claude_code_sdk")
AGENT_CAP = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"


def _agent_sdk(m: _Mod, call: ast.Call):
    """(prompt, options) expressions of a Claude Agent SDK request; None for any other call."""
    kw = _kw(call)
    prompt = kw.get("prompt") if "prompt" in kw else call.args[0] if call.args and not isinstance(call.args[0], ast.Starred) else None
    dotted = m.al.resolve(call.func) or ""
    if dotted.split(".")[0] in AGENT_SDK and dotted.rsplit(".", 1)[-1] == "query":
        return prompt, kw.get("options")
    f = call.func
    if isinstance(f, ast.Attribute) and f.attr == "query":
        held = ast.unparse(f.value)
        for n in _walk(m.tree):      # `async with ClaudeSDKClient(options=o) as client:` / `self.client = ClaudeSDKClient(o)`
            pairs = [(it.optional_vars, it.context_expr) for it in n.items] if isinstance(n, (ast.With, ast.AsyncWith)) else \
                [(t, n.value) for t in n.targets] if isinstance(n, ast.Assign) else []
            for tgt, val in pairs:
                if tgt is None or ast.unparse(tgt) != held or not isinstance(val, ast.Call):
                    continue
                vd = m.al.resolve(val.func) or ""
                if vd.split(".")[0] in AGENT_SDK and vd.rsplit(".", 1)[-1] == "ClaudeSDKClient":
                    vk = _kw(val)
                    return prompt, vk.get("options") if "options" in vk else val.args[0] if val.args else None
    return None


def _agent_request(r: Render, m: _Mod, prompt, opts) -> dict:
    fields = _dict_fields(r, opts) if opts is not None else {}
    msgs: list[P.Message] = []
    sp = fields.get("system_prompt")
    if isinstance(sp, ast.Dict):        # {"type": "preset", "preset": "claude_code", "append": ...}: the CLI's prompt, then the text
        d = {k.value: v for k, v in zip(sp.keys, sp.values) if isinstance(k, ast.Constant)}
        parts = P.unk("the Claude Code preset system prompt", m.where(sp)) + (r.text(d["append"]) if "append" in d else [])
        msgs.append(P.Message("system", parts))
    elif sp is not None:
        msgs.append(P.Message("system", r.text(sp)))
    if prompt is not None:
        msgs += r.messages(prompt) if not isinstance(prompt, (ast.Constant, ast.JoinedStr, ast.BinOp)) else [P.Message("user", r.text(prompt))]
    env = _dict_fields(r, fields["env"]) if fields.get("env") is not None else {}
    cap_e = env.get(AGENT_CAP)
    if isinstance(cap_e, ast.Call) and ast.unparse(cap_e.func) == "str" and cap_e.args:
        cap_e = cap_e.args[0]       # `str(n)`
    if isinstance(cap_e, ast.Constant) and isinstance(cap_e.value, str) and cap_e.value.isdigit():
        cap_e = ast.Constant(int(cap_e.value))
    tkeys = [k for k in ("thinking", "max_thinking_tokens", "effort") if k in fields]
    thinking = [k for k in tkeys if not _think_off(m, fields[k])]
    r.knobs = {n.id for k in ("model",) if k in fields for n in _walk(fields[k]) if isinstance(n, ast.Name)} & r.params
    of = fields.get("output_format")
    return {"msgs": msgs, "model": _model_of(r, fields["model"]) if "model" in fields else "", "cap": _int(r, cap_e) if cap_e is not None else None,
            "cap_key": AGENT_CAP if cap_e is not None else "", "cap_given": cap_e is not None, "structured": ["output_format"] if of is not None else [],
            "stream": False, "thinking": thinking, "thinking_off": bool(tkeys) and not thinking, "cache_control": True,
            "schema": _find_schema(_plain(m, of)) if of is not None else None}


# --- LangChain ---------------------------------------------------------------------------------------------------------
# A request is `<runnable>.invoke|ainvoke|stream|astream|batch|abatch(...)` where the runnable holds a chat model of LangChain:
# a constructor imported from a langchain package (`ChatOpenAI(...)`, `init_chat_model(...)`), a value annotated with one
# (`llm: BaseChatModel`), that model wrapped (`.with_structured_output(X)`, `.bind_tools(...)`), composed (`prompt | llm |
# parser`) or handed to an agent (`create_agent(model=llm, system_prompt=...)`). The model is followed through locals, an
# enclosing function, `self.` attributes, module constants, functions of the repository that return it, and one call up.
LC_RUN = {"invoke", "ainvoke", "stream", "astream", "batch", "abatch", "astream_events"}
LC_WRAP = {"with_structured_output", "bind_tools", "bind", "with_retry", "with_fallbacks", "with_config", "with_types"}
LC_MODEL = re.compile(r"^(Base(Chat|Language)Model|(Azure)?Chat[A-Z]\w*|init_chat_model|LanguageModelLike)$")
LC_AGENT = {"create_agent", "create_react_agent", "create_tool_calling_agent"}
LC_ROLES = {"system": "system", "human": "user", "user": "user", "ai": "assistant", "assistant": "assistant", "placeholder": "history"}


def _lc_name(m: _Mod, f) -> str:
    """The last name of a callee or annotation imported from a langchain / langgraph package ('' otherwise)."""
    dotted = m.al.resolve(f) if isinstance(f, (ast.Name, ast.Attribute)) else ""
    return dotted.rsplit(".", 1)[-1] if dotted.split(".")[0].startswith(("langchain", "langgraph")) else ""


def _lc_typed(m: _Mod, ann) -> bool:
    return ann is not None and any(LC_MODEL.match(_lc_name(m, n)) for n in _walk(ann) if isinstance(n, ast.Name))


def _lc_obj(m: _Mod, fn, e, at: int, depth: int = 0):
    """What a runnable holds: {"model", "ctor", "prompt", "struct", "agent", "binds"} (each (module, function, node)), or None
    when it is not read as holding a LangChain chat model or prompt."""
    if e is None or depth > 14:
        return None
    if isinstance(e, ast.Await):
        e = e.value
    if isinstance(e, (ast.BoolOp, ast.IfExp)):      # `llm or make_llm()`, `a if fast else b`: the one built here first
        got = [g for x in (e.values if isinstance(e, ast.BoolOp) else [e.body, e.orelse]) for g in [_lc_obj(m, fn, x, at, depth + 1)] if g]
        return next((g for g in got if g.get("ctor")), got[0] if got else None)
    if isinstance(e, ast.BinOp) and isinstance(e.op, ast.BitOr):
        a, b = _lc_obj(m, fn, e.left, at, depth + 1), _lc_obj(m, fn, e.right, at, depth + 1)
        if not a or not b:
            return (a or b) if (a or b or {}).get("model") else None
        out = dict(b)
        for k, v in a.items():
            if v and (k != "binds" or not out.get(k)):
                out[k] = out.get(k) or v
        return out
    if isinstance(e, ast.Call):
        f = e.func
        lc = _lc_name(m, f)
        if lc in LC_AGENT:
            kw = _kw(e)
            arg = kw.get("model", e.args[0] if e.args else None)
            inner = _lc_obj(m, fn, arg, at, depth + 1) or {}
            return {**inner, "model": True, "agent": (m, fn, e), "struct": inner.get("struct") or ((m, fn, e) if "response_format" in kw else None),
                    "named": arg if isinstance(arg, (ast.Constant, ast.JoinedStr)) else inner.get("named")}
        if lc and LC_MODEL.match(lc):
            return {"model": True, "ctor": (m, fn, e)}
        if lc in ("ChatPromptTemplate", "PromptTemplate") or (isinstance(f, ast.Attribute) and f.attr in ("from_messages", "from_template")
                                                                and _lc_name(m, f.value) in ("ChatPromptTemplate", "PromptTemplate")):
            return {"model": False, "prompt": (m, fn, e)}
        if isinstance(f, ast.Attribute) and f.attr in LC_WRAP:
            inner = _lc_obj(m, fn, f.value, at, depth + 1)
            if inner:
                inner = dict(inner)
                if f.attr == "with_structured_output":
                    inner["struct"] = (m, fn, e)
                else:
                    inner["binds"] = list(inner.get("binds") or []) + [(m, fn, e)]
            return inner
        target = _repo_def(m, f)
        if target is not None:
            tm, tfn = target
            for ret in [x for x in _walk(tfn) if isinstance(x, ast.Return) and x.value is not None and tm.func_of(x) is tfn]:
                got = _lc_obj(tm, tfn, ret.value, ret.lineno, depth + 1)
                if got and got.get("model"):
                    if got.get("ctor") and got["ctor"][1] is tfn:
                        got = {**got, "ctor_call": (m, fn, e)}       # the constructor's arguments are this call's
                    return got
        return None
    if isinstance(e, ast.Name):
        return _lc_var(m, fn, e.id, at, depth)
    if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id in ("self", "cls"):
        cls = m.class_of(e)
        for st in _walk(cls) if cls is not None else ():
            tgt = st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1 else st.target if isinstance(st, ast.AnnAssign) else None
            if isinstance(tgt, ast.Attribute) and tgt.attr == e.attr and isinstance(tgt.value, ast.Name) and tgt.value.id == "self" or \
                    isinstance(st, ast.AnnAssign) and isinstance(tgt, ast.Name) and tgt.id == e.attr and m.parents.get(st) is cls:
                if isinstance(st, ast.AnnAssign) and _lc_typed(m, st.annotation) and st.value is None:
                    return {"model": True}
                got = _lc_obj(m, m.func_of(st), st.value, st.lineno, depth + 1) if st.value is not None else None
                if got:
                    return got
    return None


def _repo_def(m: _Mod, f):
    """(module, function) of the repository a call names: a function of the file, an imported one, or a method of the class."""
    if isinstance(f, ast.Name):
        if f.id in m.funcs:
            return m, m.funcs[f.id]
        got = m.imported(f.id)
        other = m.repo.mod(got[0]) if got and got[1] else None
        if other is not None and got[1] in other.funcs:
            return other, other.funcs[got[1]]
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        if f.value.id in ("self", "cls"):
            cls, seen = m.class_of(f), 0
            while cls is not None and seen < 4:     # the class, then a base class of the same file
                meth = next((s for s in cls.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == f.attr), None)
                if meth is not None:
                    return m, meth
                cls = next((m.classes[b.id] for b in cls.bases if isinstance(b, ast.Name) and b.id in m.classes), None)
                seen += 1
            return None
        got = m.imported(f.value.id)
        other = m.repo.mod(got[0]) if got and not got[1] else None
        if other is not None and f.attr in other.funcs:
            return other, other.funcs[f.attr]
    return None


def _lc_var(m: _Mod, fn, name: str, at: int, depth: int):
    """A name: its last write before the line, a parameter (its annotation, its FastAPI dependency, the callers' argument), a
    name of an enclosing function, a module constant, or an imported one."""
    scope = fn
    while scope is not None:
        sets = [w for w in _write_index(m, scope).get(name, ()) if w[1].lineno < at and w[0] == "set" and m.func_of(w[1]) is scope]
        if sets:
            return _lc_obj(m, scope, sets[-1][2], sets[-1][1].lineno, depth + 1)
        a = scope.args
        arg = next((x for x in a.posonlyargs + a.args + a.kwonlyargs if x.arg == name), None)
        if arg is not None:
            return _lc_param(m, scope, arg, depth)
        at = scope.lineno
        scope = m.func_of(scope)
    if name in m.consts:
        return _lc_obj(m, None, m.consts[name], 10**9, depth + 1)
    got = m.imported(name)
    other = m.repo.mod(got[0]) if got and got[1] else None
    if other is not None and got[1] in other.consts:
        return _lc_obj(other, None, other.consts[got[1]], 10**9, depth + 1)
    return None


def _lc_param(m: _Mod, fn, arg, depth: int):
    ann = arg.annotation
    dep = next((n for n in _walk(ann) if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "Depends"
                and n.args), None) if ann is not None else None
    if dep is not None:         # `llm: Annotated[BaseChatModel, Depends(get_llm)]`: what the dependency returns
        got = _lc_obj(m, fn, ast.copy_location(ast.Call(func=dep.args[0], args=[], keywords=[]), dep), fn.lineno, depth + 1)
        if got and got.get("model"):
            return got
    if depth < 10:              # one call up: the argument a caller of the repository hands in
        got = _lc_caller_arg(m, fn, arg.arg, depth)
        if got:
            return got
    return {"model": True} if _lc_typed(m, ann) else None


def _lc_caller_arg(m: _Mod, fn, pname: str, depth: int):
    names = [a.arg for a in fn.args.posonlyargs + fn.args.args]
    idx = names.index(pname) if pname in names else -1
    if names and names[0] in ("self", "cls"):
        idx -= 1
    texts = m.repo.__dict__.setdefault("_texts", {})
    for rel in m.repo.files:
        if rel not in texts:
            texts[rel] = read_text(m.repo.root / rel) or ""
        cm = m.repo.mod(rel) if fn.name in texts[rel] else None
        if cm is None:
            continue
        for call in _walk(cm.tree):
            if not isinstance(call, ast.Call):
                continue
            args = call.args
            if _repo_def(cm, call.func) != (m, fn):
                # the function handed to a pool or a thread with its arguments after it (`executor.submit(f, model, item)`,
                # `asyncio.to_thread(f, ...)`, `loop.run_in_executor(None, f, ...)`, `functools.partial(f, ...)`)
                name = getattr(call.func, "attr", getattr(call.func, "id", ""))
                j = next((i for i, x in enumerate(call.args) if isinstance(x, (ast.Name, ast.Attribute)) and _repo_def(cm, x) == (m, fn)), -1) \
                    if name in ("submit", "to_thread", "run_in_executor", "partial", "apply_async", "spawn") else -1
                if j < 0:
                    continue
                args = call.args[j + 1:]
                if name == "apply_async" and args and isinstance(args[0], ast.Tuple):
                    args = args[0].elts
            a = next((k.value for k in call.keywords if k.arg == pname), None)
            if a is None and 0 <= idx < len(args) and not isinstance(args[idx], ast.Starred):
                a = args[idx]
            got = _lc_obj(cm, cm.func_of(call), a, call.lineno, depth + 2) if a is not None else None
            if got and got.get("model"):
                return got
    return None


def _lc_api(info: dict, model: str) -> str:
    ctor = info.get("ctor")
    name = _lc_name(ctor[0], ctor[2].func) if ctor else ""
    hint = name + " " + model
    if ctor and name == "init_chat_model":
        hint += " " + " ".join(ast.unparse(k.value) for k in ctor[2].keywords if k.arg == "model_provider")
    if re.search(r"(?i)anthropic|claude", hint):
        return "anthropic"
    if re.search(r"(?i)google|gemini|vertex", hint):
        return "gemini"
    return "openai_chat"


def _lc_template(r: Render, call: ast.Call) -> list[P.Message]:
    """The messages of `ChatPromptTemplate.from_messages([...])` / `.from_template("...")`; `{name}` slots change per call."""
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg in ("messages", "template")), None)
    if arg is None:
        return []
    msgs = r.messages(arg) if isinstance(arg, (ast.List, ast.Tuple, ast.Name)) else [P.Message("user", r.text(arg))]
    out = []
    for msg in msgs:
        parts: list[P.Part] = []
        for p in msg.parts:
            if p.kind != P.LIT:
                parts.append(p)
                continue
            for piece in re.split(r"(?<!\{)(\{[A-Za-z_]\w*\})(?!\})", p.text):
                if re.fullmatch(r"\{[A-Za-z_]\w*\}", piece):
                    parts += P.var(piece[1:-1], p.where)
                elif piece:
                    parts += P.lit(piece.replace("{{", "{").replace("}}", "}"), p.where)
        out.append(P.Message(msg.role, parts))
    return out


def _lc_site(m: _Mod, call: ast.Call):
    """(info, how) when a call runs a LangChain runnable that holds a chat model."""
    f = call.func
    if not (isinstance(f, ast.Attribute) and f.attr in LC_RUN):
        return None
    info = _lc_obj(m, m.func_of(call), f.value, call.lineno)
    return info if info and info.get("model") else None


def _lc_request(r: Render, m: _Mod, call: ast.Call, info: dict) -> dict:
    ctor, agent, struct = info.get("ctor"), info.get("agent"), info.get("struct")
    kw: dict = {}
    for got in [ctor] + list(info.get("binds") or []):
        if got:
            kw.update(_kw(got[2]))
    bind = {}
    if ctor and info.get("ctor_call") and ctor[1] is not None:
        cm, cfn, ccall = info["ctor_call"]
        ccr = Render(cm, cfn, ccall.lineno)
        names = [a.arg for a in ctor[1].args.posonlyargs + ctor[1].args.args if a.arg not in ("self", "cls")]
        bind = {n: ccr.text(a) for n, a in zip(names, ccall.args) if not isinstance(a, ast.Starred)}
        bind.update({k.arg: ccr.text(k.value) for k in ccall.keywords if k.arg})
    cr = Render(ctor[0], ctor[1], ctor[2].lineno, bind) if ctor else None
    mexpr = kw.get("model", kw.get("model_name", ctor[2].args[0] if ctor and ctor[2].args else None)) if ctor else info.get("named")
    model = ""
    if mexpr is not None:
        got = (cr or r).text(mexpr) if ctor else Render(agent[0], agent[1], agent[2].lineno).text(mexpr)
        model = P.text_of(got) if P.static(got) else ""
    cap_key = next((k for k in CAP_KEYS if k in kw), "")
    cap = _int(cr, kw[cap_key]) if cap_key and cr is not None else None
    via_agent = bool(struct and agent and struct[2] is agent[2])
    msgs: list[P.Message] = []
    if agent:
        akw = _kw(agent[2])
        ar = Render(agent[0], agent[1], agent[2].lineno)
        if akw.get("tools") is not None:
            msgs.append(P.Message("tools", P.unk("tools", agent[0].where(akw["tools"]))))
        sp = akw.get("system_prompt", akw.get("prompt", akw.get("state_modifier")))
        if sp is not None:
            msgs += ar.messages(sp, "system") if isinstance(sp, ast.Call) and getattr(sp.func, "id", "") in MSG_CLASSES else [P.Message("system", ar.text(sp))]
    if any(b[2].func.attr == "bind_tools" for b in info.get("binds") or []):
        msgs.append(P.Message("tools", P.unk("tools", m.where(call))))
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "input"), None)
    if info.get("prompt"):
        pm, pfn, pcall = info["prompt"]
        msgs += _lc_template(Render(pm, pfn, pcall.lineno), pcall)
        if arg is not None:
            r.text(arg)         # the template's values: their parameters are the caller's
    elif isinstance(arg, ast.Dict) and agent:
        d = {k.value: v for k, v in zip(arg.keys, arg.values) if isinstance(k, ast.Constant)}
        msgs += r.messages(d.get("messages"))
    elif arg is not None:
        msgs += r.messages(arg)
    schema = None
    sx = (_kw(struct[2]).get("response_format") if via_agent else struct[2].args[0] if struct[2].args else None) if struct else None
    if isinstance(sx, ast.Call) and sx.args:     # ToolStrategy(Model)
        sx = sx.args[0]
    if sx is not None:
        schema = _find_schema(_plain(struct[0], sx))
    struct_raw = struct and any(k.arg == "include_raw" and ast.unparse(k.value) == "True" for k in struct[2].keywords)
    src = ast.unparse(ctor[2]) if ctor else ""
    thinking = [k for k in ("thinking", "reasoning_effort", "reasoning", "thinking_budget") if k in kw and not THINK_OFF.search(ast.unparse(kw[k]))]
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key),
            "structured": (["response_format"] if via_agent else ["with_structured_output"]) if struct else [],
            "stream": call.func.attr in ("stream", "astream", "astream_events"), "thinking": thinking, "cache_control": "cache_control" in src,
            "schema": schema, "api": _lc_api(info, model), "on_cut": "parse" if struct and not struct_raw and not via_agent else ""}


# --- LlamaIndex ------------------------------------------------------------------------------------------------------
# A request is a query or chat engine run (`index.as_query_engine().query(q)`, `.aquery`, `.chat`), an LLM of
# llama_index.llms called directly (`llm.complete(p)`, `.chat(msgs)`), or the build or insert of an index whose
# extractors ask the LLM per chunk (PropertyGraphIndex, KnowledgeGraphIndex, DocumentSummaryIndex, TreeIndex).
# The LLM is the engine's `llm=` or the global `Settings.llm = Ollama(...)`.
LI_RUN = {"query", "aquery", "chat", "achat", "stream_chat", "astream_chat", "complete", "acomplete", "stream_complete",
          "astream_complete", "predict", "apredict", "structured_predict", "astructured_predict"}
LI_ENGINE = {"as_query_engine", "as_chat_engine"}
LI_LLM_INDEX = re.compile(r"^(PropertyGraphIndex|KnowledgeGraphIndex|DocumentSummaryIndex|TreeIndex)$")
# Retrievers embed the query with the index's embedding model (`index.as_retriever(..).retrieve(q)`); a fusion retriever
# also asks the LLM for `num_queries - 1` rewrites of the query (4 by default). An ingestion pipeline whose transformations
# hold an embedding model embeds every node it makes. Embedding models are called directly too (`aget_text_embedding`).
LI_RETRIEVER = re.compile(r"^(VectorIndexRetriever|VectorIndexAutoRetriever|QueryFusionRetriever)$")
LI_EMBED_CALL = {"get_text_embedding", "aget_text_embedding", "get_query_embedding", "aget_query_embedding", "get_text_embedding_batch",
                 "aget_text_embedding_batch", "get_agg_embedding_from_queries", "aget_agg_embedding_from_queries"}
# LlamaIndex LLM classes whose own default output limit is sent when none is given (llama-index-llms-openrouter:
# max_tokens defaults to DEFAULT_NUM_OUTPUTS, 256)
LI_DEFAULT_CAP = {"OpenRouter": 256}


def _li_name(m: _Mod, f) -> str:
    dotted = m.al.resolve(f) if isinstance(f, (ast.Name, ast.Attribute)) else ""
    return dotted.rsplit(".", 1)[-1] if dotted.split(".")[0] == "llama_index" else ""


def _li_obj(m: _Mod, fn, e, depth: int = 0) -> dict | None:
    """What a LlamaIndex object is: {"kind": engine|llm|index, "llm": ctor call or None, "mod": module} or None."""
    if e is None or depth > 6:
        return None
    if isinstance(e, ast.Await):
        e = e.value
    if isinstance(e, ast.Call):
        f = e.func
        name = _li_name(m, f)
        if name and (name.endswith(("QueryEngine", "ChatEngine")) or isinstance(f, ast.Attribute) and f.attr == "from_args"
                     and _li_name(m, f.value).endswith(("QueryEngine", "ChatEngine"))):
            return {"kind": "engine", "llm": _kw(e).get("llm"), "mod": m}
        if isinstance(f, ast.Attribute) and f.attr in LI_ENGINE:
            return {"kind": "engine", "llm": _kw(e).get("llm"), "mod": m}
        dotted = m.al.resolve(f) if isinstance(f, (ast.Name, ast.Attribute)) else ""
        if dotted.startswith("llama_index.llms."):
            return {"kind": "llm", "llm": e, "mod": m}
        if dotted.startswith("llama_index.embeddings."):
            return {"kind": "embed", "llm": None, "embed": e, "mod": m}
        if isinstance(f, ast.Attribute) and f.attr == "as_retriever" or LI_RETRIEVER.match(name or ""):
            kw = _kw(e)
            return {"kind": "retriever", "llm": kw.get("llm"), "embed": kw.get("embed_model"), "mod": m, "call": e,
                    "fusion": name == "QueryFusionRetriever"}
        if name == "IngestionPipeline":
            tr = _kw(e).get("transformations")
            for x in tr.elts if isinstance(tr, (ast.List, ast.Tuple)) else []:
                got = _li_obj(m, fn, x, depth + 1)
                if got and got["kind"] == "embed":
                    return {"kind": "pipeline", "llm": None, "embed": got.get("embed"), "embed_mod": got["mod"], "mod": m}
            return None
        base = f.value if isinstance(f, ast.Attribute) and f.attr in ("from_documents", "from_existing", "load_index_from_storage") else f
        if LI_LLM_INDEX.match(_li_name(m, base) or ""):
            return {"kind": "index", "llm": _kw(e).get("llm"), "mod": m}
        return None
    if isinstance(e, ast.Attribute) and ast.unparse(e) == "Settings.llm" and _li_name(m, e.value) == "Settings":
        return {"kind": "llm", "llm": None, "mod": m}
    if isinstance(e, ast.Attribute) and ast.unparse(e) == "Settings.embed_model" and _li_name(m, e.value) == "Settings":
        return {"kind": "embed", "llm": None, "mod": m}
    if isinstance(e, ast.Name) or isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id == "self":
        want = ast.unparse(e)
        scope = m.class_of(e) if want.startswith("self.") else fn
        got = _li_assigned(m, scope if scope is not None else m.tree, want, depth)
        if got:
            return got
        if isinstance(e, ast.Name) and scope is not None and not any(
                e.id == a.arg for a in scope.args.posonlyargs + scope.args.args + scope.args.kwonlyargs):
            # a name of the module (set at its top level, also inside an `if`), or imported from a module of the
            # repository that builds it once and shares it (`from app.llm import llm`, then `await llm.achat(..)`)
            got = _li_assigned(m, m.tree, want, depth, top=True)
            if got:
                return got
        if isinstance(e, ast.Name) and e.id in m.imports and depth < 4:
            module, attr, level = m.imports[e.id]
            f = m.repo.module_file(module, m.rel, level) if attr else ""
            other = m.repo.mod(f) if f and f != m.rel else None
            if other is not None and "llama_index" in other.src:
                return _li_assigned(other, other.tree, attr, depth + 1, top=True)
    return None


def _li_assigned(m: _Mod, scope, want: str, depth: int, top: bool = False) -> dict | None:
    """The LlamaIndex object a name is set to in a scope (top: the module's own statements, not its functions')."""
    for st in _walk(scope):
        tgt = st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1 else st.target if isinstance(st, ast.AnnAssign) else None
        if tgt is not None and ast.unparse(tgt) == want and getattr(st, "value", None) is not None:
            if top and m.func_of(st) is not None:
                continue
            got = _li_obj(m, m.func_of(st), st.value, depth + 1)
            if got:
                return got
    return None


def _li_site(m: _Mod, call: ast.Call):
    """(info) when a call runs a LlamaIndex engine or LLM, or builds or inserts into an index whose extractors ask the LLM."""
    if not m.has("llama_index"):
        return None
    f = call.func
    if not isinstance(f, ast.Attribute):
        return None
    if f.attr in LI_RUN:
        got = _li_obj(m, m.func_of(call), f.value)
        if got is None and f.attr in ("query", "aquery", "chat", "achat", "stream_chat", "astream_chat") and \
                re.search(r"(?:query|chat)_engine$", ast.unparse(f.value)):
            got = {"kind": "engine", "llm": None, "mod": m}      # an engine handed back by a helper (`engine, rev = prepare()`)
        return got if got and got["kind"] in ("engine", "llm") else None
    if f.attr in ("retrieve", "aretrieve"):
        got = _li_obj(m, m.func_of(call), f.value)
        return got if got and got["kind"] == "retriever" else None
    if f.attr in LI_EMBED_CALL:
        got = _li_obj(m, m.func_of(call), f.value)
        return got if got and got["kind"] == "embed" else None
    if f.attr in ("run", "arun"):
        got = _li_obj(m, m.func_of(call), f.value)
        return got if got and got["kind"] == "pipeline" else None
    if f.attr in ("from_documents", "insert", "insert_nodes", "refresh_ref_docs"):
        base = f.value if f.attr != "from_documents" else None
        if base is None:
            return {"kind": "index", "llm": _kw(call).get("llm"), "mod": m} if LI_LLM_INDEX.match(_li_name(m, f.value) or "") else None
        got = _li_obj(m, m.func_of(call), base)
        return got if got and got["kind"] == "index" else None
    return None


def _li_llm_ctor(m: _Mod, info: dict):
    """The LLM constructor call: the engine's `llm=` read to its constructor, else `Settings.llm = X(...)` in the file,
    then in the repository when one file sets it."""
    e = info.get("llm")
    if isinstance(e, ast.Call):
        return info.get("mod") or m, e
    if e is not None:
        em = info.get("mod") or m
        got = _li_obj(em, em.func_of(e), e)
        if got and isinstance(got.get("llm"), ast.Call):
            return got["mod"], got["llm"]
    return _li_setting(m, "Settings.llm")


def _li_setting(m: _Mod, key: str):
    """`Settings.llm = X(...)` / `Settings.embed_model = X(...)`: in the file, else in the repository when a file sets it
    (to a constructor, or to a name the file builds)."""
    setters = m.repo.__dict__.setdefault("_li_setters", {})
    if key not in setters:      # the files that set it, read once per repository
        setters[key] = [rel for rel in m.repo.files if rel.endswith(".py") and key in (read_text(m.repo.root / rel) or "")]
    for mm in [m] + [x for x in (m.repo.mod(rel) for rel in setters[key] if rel != m.rel) if x]:
        for st in _walk(mm.tree):
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and ast.unparse(st.targets[0]) == key:
                if isinstance(st.value, ast.Call):
                    return mm, st.value
                got = _li_obj(mm, mm.func_of(st), st.value)
                k = "embed" if key.endswith("embed_model") else "llm"
                if got and isinstance(got.get(k), ast.Call):
                    return got.get("embed_mod") or got["mod"], got[k]
    return None, None


def _li_embed_ctor(m: _Mod, info: dict):
    """The embedding model's constructor: given to the retriever, pipeline or call, else the index's, else Settings'."""
    e = info.get("embed")
    em = info.get("embed_mod") or info.get("mod") or m
    if isinstance(e, ast.Call):
        return em, e
    if e is not None:
        got = _li_obj(em, em.func_of(e), e)
        if got and isinstance(got.get("embed"), ast.Call):
            return got.get("embed_mod") or got["mod"], got["embed"]
    return _li_setting(m, "Settings.embed_model")


def _li_embed_request(m: _Mod, info: dict) -> dict:
    cm, ctor = _li_embed_ctor(m, info)
    name = _li_name(cm, ctor.func) if ctor is not None else ""
    model = ""
    kw = _kw(ctor) if ctor is not None else {}
    mx = kw.get("model_name", kw.get("model"))
    if mx is not None:
        got = Render(cm, cm.func_of(ctor), ctor.lineno).text(mx)
        model = P.text_of(got) if P.static(got) else ""
    prov = next((p for rx, p in ((r"Azure", "azure"), (r"OpenAI", "openai"), (r"Cohere", "cohere"), (r"Voyage", "voyage"),
                                  (r"Vertex|Gemini|Google", "vertex"), (r"Ollama", "ollama"), (r"Bedrock", "bedrock"))
                 if re.search(rx, name)), "openai-compatible" if name else "")
    return {"msgs": [], "model": model, "cap": None, "cap_key": "", "cap_given": False, "structured": [], "stream": False,
            "thinking": [], "cache_control": False, "schema": None, "api": "embeddings", "provider": prov, "embed_class": name}


def _li_request(r: Render, m: _Mod, call: ast.Call, info: dict) -> dict:
    cm, ctor = _li_llm_ctor(m, info)
    kw = _kw(ctor) if ctor is not None else {}
    cr = Render(cm, cm.func_of(ctor), ctor.lineno) if ctor is not None else None
    model = ""
    if "model" in kw and cr is not None:
        got = cr.text(kw["model"])
        model = P.text_of(got) if P.static(got) else ""
    extra = kw.get("additional_kwargs")
    fields = dict(kw)
    if isinstance(extra, ast.Dict) and cr is not None:
        fields.update({k: v for k, v in _dict_fields(cr, extra).items() if k not in fields})
    cap_key = next((k for k in CAP_KEYS if k in fields), "")
    cap = _int(cr, fields[cap_key]) if cap_key and cr is not None else None
    cls = _li_name(cm, ctor.func) if ctor is not None else ""
    given = bool(cap_key)
    if not cap_key and cls in LI_DEFAULT_CAP and not any(k.arg is None for k in ctor.keywords):
        cap_key, cap = "max_tokens", LI_DEFAULT_CAP[cls]       # the class's own default is sent
    name = cls + " " + model
    api = "anthropic" if re.search(r"(?i)anthropic|claude", name) else "gemini" if re.search(r"(?i)gemini|google|vertex", name) else "openai_chat"
    msgs: list[P.Message] = []
    if info["kind"] != "index" and call.args:
        msgs = r.messages(call.args[0]) if call.func.attr in ("chat", "achat", "stream_chat", "astream_chat") else \
            [P.Message("user", r.text(call.args[0]))]
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": given, "structured": [],
            "stream": call.func.attr.startswith(("stream", "astream")), "thinking": [], "cache_control": False, "schema": None, "api": api}


# --- Strands Agents -----------------------------------------------------------------------------------------------------
# `agent = Agent(model=BedrockModel(model_id=.., max_tokens=..), system_prompt=.., tools=[..])`, then `agent(prompt)`,
# `await agent.invoke_async(prompt)`, `agent.stream_async(prompt)` or `agent.structured_output(Model, prompt)`: one request per
# model turn of the agent's loop (Bedrock Converse by default). The agent is built in the function, or returned by a function
# of the repository (`agent = build_agent(..)`).
STRANDS_RUN = {"invoke_async", "stream_async", "structured_output", "structured_output_async", "invoke"}


def _strands_ctor(m: _Mod, fn, e, depth: int = 0):
    """(module, Agent(...) call) a value is, or None."""
    if e is None or depth > 3:
        return None
    if isinstance(e, ast.Await):
        e = e.value
    if isinstance(e, ast.Call):
        dotted = m.al.resolve(e.func) if isinstance(e.func, (ast.Name, ast.Attribute)) else ""
        if dotted in ("strands.Agent", "strands.agent.Agent", "strands.agent.agent.Agent"):
            return m, e
        got = _repo_def(m, e.func)
        if got is not None:
            hm, hfn = got
            rets = [n.value for n in _walk(hfn) if isinstance(n, ast.Return) and n.value is not None and hm.func_of(n) is hfn]
            for x in rets:
                hit = _strands_ctor(hm, hfn, x, depth + 1)
                if hit:
                    return hit
        return None
    if isinstance(e, ast.Name) and fn is not None:
        for n in _walk(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and n.targets[0].id == e.id:
                hit = _strands_ctor(m, m.func_of(n), n.value, depth + 1)
                if hit:
                    return hit
    return None


def _strands_site(m: _Mod, call: ast.Call):
    if not m.has("strands"):
        return None
    f, fn = call.func, m.func_of(call)
    if isinstance(f, ast.Attribute) and f.attr in STRANDS_RUN:
        return _strands_ctor(m, fn, f.value)
    if isinstance(f, (ast.Name, ast.Call)) and (call.args or call.keywords):
        return _strands_ctor(m, fn, f)
    return None


def _strands_request(r: Render, m: _Mod, call: ast.Call, got) -> dict:
    am, actor = got
    akw = _kw(actor)
    ar = Render(am, am.func_of(actor), actor.lineno)
    msgs: list[P.Message] = []
    if akw.get("tools") is not None:
        msgs.append(P.Message("tools", P.unk("tools", am.where(akw["tools"]))))
    if akw.get("system_prompt") is not None:
        msgs.append(P.Message("system", ar.text(akw["system_prompt"])))
    if am is not m or am.func_of(actor) is not m.func_of(call):
        msgs.append(P.Message("history", P.var("the agent's conversation", m.where(call))))     # an agent kept across calls
    f = call.func
    structured = isinstance(f, ast.Attribute) and f.attr.startswith("structured_output")
    args = call.args[1:] if structured else call.args
    if args:
        msgs.append(P.Message("user", r.text(args[0])))
    model, cap, cap_key, prov = "", None, "", "bedrock"
    mx = akw.get("model")
    mc = mx if isinstance(mx, ast.Call) else None
    if isinstance(mx, ast.Name) and am.func_of(actor) is not None:     # `model = BedrockModel(..)` above it
        mc = next((n.value for n in _walk(am.func_of(actor)) if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name) and n.targets[0].id == mx.id and isinstance(n.value, ast.Call)), None)
    if mc is not None and re.search(r"Model$", ast.unparse(mc.func)):
        mkw = _kw(mc)
        mr = Render(am, am.func_of(mc), mc.lineno)
        if mkw.get("model_id") is not None:
            t = mr.text(mkw["model_id"])
            model = P.text_of(t) if P.static(t) else ""
        cap_key = next((k for k in CAP_KEYS if k in mkw), "")
        cap = _int(mr, mkw[cap_key]) if cap_key else None
        cls = ast.unparse(mc.func).rsplit(".", 1)[-1]
        prov = "anthropic" if cls.startswith("Anthropic") else "openai-compatible" if cls.startswith(("OpenAI", "LiteLLM")) else \
            "google" if cls.startswith("Gemini") else "bedrock" if cls.startswith("Bedrock") else ""
    elif isinstance(mx, ast.Constant) and isinstance(mx.value, str):
        model = mx.value
    return {"msgs": msgs, "model": model, "cap": cap, "cap_key": cap_key, "cap_given": bool(cap_key),
            "structured": ["structured_output"] if structured else [], "stream": isinstance(f, ast.Attribute) and f.attr == "stream_async",
            "thinking": [], "cache_control": False, "schema": None, "api": "anthropic" if "claude" in model or prov == "anthropic" else "openai_chat",
            "provider": prov}


def _blocks(r: Render, e) -> list[P.Part]:
    """A system prompt given as text or as content blocks (`[{"type": "text", "text": ..., "cache_control": ...}]`)."""
    if isinstance(e, (ast.List, ast.Tuple)):
        out = []
        for b in e.elts:
            if isinstance(b, ast.Dict):
                d = {k.value: v for k, v in zip(b.keys, b.values) if isinstance(k, ast.Constant)}
                out += r.text(d["text"]) if "text" in d else P.unk("block", r.m.where(b))
            else:
                out += r.text(b)
        return out
    return r.text(e)


def _symbol(m: _Mod, fn) -> str:
    if fn is None:
        return "<module>"
    cls = m.class_of(fn)
    return f"{cls.name}.{fn.name}" if cls is not None else fn.name


def _usage(m: _Mod, fn, call: ast.Call, text: bool = False) -> dict:
    """What the function does with the reply: reads why it stopped, takes the text, parses it, returns the reply itself."""
    body = ast.get_source_segment(m.src, fn) if fn is not None else m.src
    body = body or ""
    after = body
    try:
        start = call.lineno - fn.lineno if fn is not None else 0
        after = "\n".join(body.splitlines()[max(start, 0):])
    except Exception:       # noqa: BLE001
        pass
    target = None
    st = _stmt_of(m, call)
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
        target = st.targets[0].id
    if isinstance(st, (ast.With, ast.AsyncWith)):       # `with client.messages.stream(...) as stream:`
        target = next((it.optional_vars.id for it in st.items if isinstance(it.optional_vars, ast.Name)
                       and any(x is call for x in _walk(it.context_expr))), None)
    returns_reply = isinstance(st, ast.Return) and (st.value is call or (isinstance(st.value, ast.Await) and st.value.value is call))
    if target and fn is not None:
        returns_reply = returns_reply or any(isinstance(r, ast.Return) and r.value is not None and _is_reply(r.value, target)
                                             for r in _walk(fn))
    if fn is not None and not returns_reply:        # the reply's text handed back with why it stopped: the caller decides
        returns_reply = any(isinstance(r, ast.Return) and r.value is not None and m.func_of(r) is fn and FINISH.search(ast.unparse(r.value))
                            for r in _walk(fn))
    returns_text = fn is not None and not returns_reply and any(
        isinstance(x, ast.Return) and x.value is not None and m.func_of(x) is fn and TEXT_USE.search(ast.unparse(x.value))
        and (any(y is call for y in _walk(x.value)) or target and re.search(rf"\b{re.escape(target)}\b", ast.unparse(x.value)))
        for x in _walk(fn))
    return {"finish_checked": P.finish_checked(body, FINISH) or _checked_by_helper(m, fn), "text_used": bool(TEXT_USE.search(after)), "parsed": bool(PARSE.search(after)),
            "returns_reply": returns_reply, "returns_text": returns_text, "reply_name": target or "", "on_cut": _on_cut(m, fn, call), "json": _json_text(m, fn, call, target, text)}


def _json_text(m: _Mod, fn, call, target, text: bool = False) -> dict | None:
    """The first parse of the reply's text as JSON after the call in the same function (json.loads, a repository helper
    named for it), when its argument reads the reply (the name it was kept in, or its text): jsontext.info."""
    if fn is None or not isinstance(call, ast.Call):
        return None
    lines = m.src.splitlines()
    for n in sorted((x for x in _walk(fn) if isinstance(x, ast.Call) and getattr(x, "lineno", 0) >= call.lineno and x is not call),
                    key=lambda x: (x.lineno, x.col_offset)):
        callee = ast.unparse(n.func)
        if not n.args or not (J.is_json_call(callee) or _parse_helper(m, n.func)) or _asks_model(m, n.func):
            continue
        if n.lineno == call.lineno and not any(x is call for x in _walk(n.args[0])):
            continue
        before = "\n".join(lines[fn.lineno - 1:n.lineno - 1])
        arg = ast.unparse(n.args[0])
        seen = arg + " " + J.assignments(before, set(re.findall(r"\b[A-Za-z_]\w*\b", arg)[:6]))
        if not (any(x is call for x in _walk(n.args[0])) or (target and re.search(rf"\b{re.escape(target)}\b", seen)) or TEXT_USE.search(seen)):
            continue
        got = J.info(m.rel, n.lineno, arg, before, "", callee, target or "", text)
        if got is not None:
            return got
    return None


def _checked_by_helper(m: _Mod, fn) -> bool:
    """Why the reply stopped handed to a function of the repository that tests it (`validate(text, reply.stop_reason)`)."""
    for n in _walk(fn) if fn is not None else []:
        if isinstance(n, ast.Call) and any(FINISH.search(ast.unparse(a)) for a in list(n.args) + [k.value for k in n.keywords]):
            got = _repo_def(m, n.func)
            if got is not None and P.finish_checked(ast.get_source_segment(got[0].src, got[1]) or "", FINISH):
                return True
    return False


FINAL = {"get_final_message", "get_final_completion", "get_final_response", "final_message", "until_done"}


def _is_reply(e, target: str) -> bool:
    """A returned value that is the reply: the name it was kept in, in a tuple (`return msg, None`), or a stream's final
    message (`return stream.get_final_message()`)."""
    if isinstance(e, ast.Await):
        e = e.value
    if isinstance(e, ast.Name):
        return e.id == target
    if isinstance(e, ast.Tuple):
        return any(_is_reply(x, target) for x in e.elts)
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in FINAL and \
        isinstance(e.func.value, ast.Name) and e.func.value.id == target


PARSE_CALL = re.compile(r"(^|\.)(loads|model_validate_json|parse_raw|literal_eval|repair_json|parse_obj|model_validate)$")


def _on_cut(m: _Mod, fn, call: ast.Call, depth: int = 0) -> str:
    """What a reply cut at its cap does after the call, in the same function: `fails` (parsed with no handler, or a handler
    that raises), `default` (parsed in a try whose handler goes on without it: a default, None, an empty value), `parse`
    (the SDK parses into a schema and raises on a cut reply), '' (not parsed here)."""
    if not isinstance(call, ast.Call):
        return ""
    sf = _sdk_func(m, call)
    if isinstance(sf, ast.Attribute) and sf.attr == "parse":
        return "parse"
    if fn is None:
        return ""
    worst = ""
    for n in _walk(fn):
        if isinstance(n, ast.Call) and getattr(n, "lineno", 0) >= call.lineno and not PARSE_CALL.search(ast.unparse(n.func)) \
                and depth < 2 and n.args and _parse_helper(m, n.func) and not _asks_model(m, n.func):
            hm, hfn = _repo_def(m, n.func)          # `parse_diagnosis(text)`: a helper of the repository that parses JSON
            inner = next((x for x in _walk(hfn) if isinstance(x, ast.Call) and PARSE_CALL.search(ast.unparse(x.func))), None)
            if inner is None:
                continue
            got = _on_cut(hm, hfn, ast.Call(func=ast.Name("_"), args=[], keywords=[], lineno=hfn.lineno), depth + 1)
            tries = [t for t in m.chain(n) if isinstance(t, ast.Try) and any(n in _walk(b) for b in t.body) and fn in m.chain(t)]
            if got == "fails" and tries and not any(isinstance(x, ast.Raise) for h in tries[0].handlers for x in _walk(h)):
                got = "default"     # the helper raises, the caller catches and goes on
            if got == "fails":
                return "fails"
            worst = worst or got
            continue
        if not isinstance(n, ast.Call) or getattr(n, "lineno", 0) < call.lineno or not PARSE_CALL.search(ast.unparse(n.func)):
            continue
        arg = ast.unparse(n.args[0]) if n.args else ""
        if J.RAW_BODY.search(arg) and not J.REPLY_PATH.search(arg):
            continue        # `json.loads(response["body"].read())`: the response envelope, not the reply's text
        tries = [a for a in m.chain(n) if isinstance(a, ast.Try) and any(n in _walk(b) for b in a.body)]
        tries = [t for t in tries if fn in m.chain(t)]
        if not tries:
            return "fails"
        handled = tries[0]
        if any(isinstance(x, ast.Raise) for h in handled.handlers for x in _walk(h)):
            return "fails"
        worst = "default"
    return worst


COPY = re.compile(r"^(list|tuple|(copy\.)?(deep)?copy)$")
SYSTEM_KW = re.compile(r"^(system|system_prompt|system_message|system_instruction|systemInstruction|instructions|developer_prompt)$")
SYSTEM_NAME = re.compile(r"(?i)^(self\.)?_*(system_?(prompt|message|instruction)s?|instructions)$")


def python_sites(root: Path, files: list[str], max_callers: int = 50) -> list[dict]:
    repo = Repo(root, files)
    FOREIGN.clear()
    _ASKS.clear()
    out: list[dict] = []
    wrappers: list[tuple] = []
    texts = {}
    for rel in files:
        src = read_text(root / rel)
        if src:
            texts[rel] = src
    defs: dict[str, int] = {}
    for src in texts.values():
        for name in re.findall(r"^\s*(?:async\s+)?def\s+(\w+)", src, re.M):
            defs[name] = defs.get(name, 0) + 1
    sends, seeds = 0, []
    for rel, src in texts.items():
        if not TRIGGER.search(src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for call in _walk(m.tree):
            if not isinstance(call, ast.Call):
                continue
            try:
                api, how = _api(m, call)
                ag = _agent_sdk(m, call) if not api else None
                lc = _lc_site(m, call) if not api and ag is None else None
                li = _li_site(m, call) if not api and ag is None and not lc else None
                sa = _strands_site(m, call) if not api and ag is None and not lc and not li else None
                if not api and not lc and ag is None and not li and not sa:
                    continue
                fn = m.func_of(call)
                r = Render(m, fn, call.lineno)
                if ag is not None:
                    req = _agent_request(r, m, ag[0], ag[1])
                    api, how = "anthropic", "agent_sdk"
                elif lc:
                    req = _lc_request(r, m, call, lc)
                    api, how = req["api"], "langchain"
                elif sa:
                    req = _strands_request(r, m, call, sa)
                    api, how = req["api"], "strands"
                elif li and li["kind"] in ("retriever", "embed", "pipeline"):
                    req = _li_embed_request(m, li)
                    api, how = "embeddings", "llamaindex"
                elif li:
                    req = _li_request(r, m, call, li)
                    api, how = req["api"], "llamaindex"
                else:
                    req = _request(r, m, call, api, how)
                if how in ("http", "sdk") and _class_asks_structure(m, fn, call):
                    req["structured"] = list(req["structured"]) + ["payload_builder"]
                sent = _sends_of(m, fn, call) if how == "http" else []
                site = _site(m, fn, call, api, how, req, at=sent[0] if sent else None)
                if api == "embeddings":     # no text reply: set aside by the reply rules, read by the timeout and loop rules
                    site.update(output="media", embedding=True)
                if req.get("on_cut") and not site["usage"].get("on_cut"):
                    site["usage"]["on_cut"] = req["on_cut"]
                hdef = _repo_def(m, call.func) if how == "sdk" and _passed_sdk(m, call) is not None else None
                if hdef is not None and P.finish_checked(ast.get_source_segment(hdef[0].src, hdef[1]) or "", FINISH):
                    site["usage"]["finish_checked"] = True      # the helper that calls the SDK method checks why the reply stopped
                site["params_used"] = sorted(r.used)
                helper = _helper_send(m, call) if how == "http" else None
                if helper is not None:
                    site["via"] = {"file": helper[0].rel, "line": helper[2].lineno, "function": helper[1].name}
                out.append(site)
                seeds.append((m, fn, call, site))
                for more in sent[1:]:       # the same request object sent again (a streamed and a plain branch)
                    out.append({**site, **{k: v for k, v in _site(m, fn, call, api, how, req, at=more).items() if k in ("line", "end_line", "code", "text")}})
                sends += 1
                follow = _head_params(req["msgs"], r.used) | getattr(r, "knobs", set())
                kwargs = _kwargs_through(fn, call) if how == "sdk" else ""
                if kwargs:      # `def create(client, **kwargs): return client.messages.create(**kwargs)`: the callers write the request
                    site["kwargs_from"] = kwargs
                dict_from = _dict_through(fn, call) if how == "sdk" and not kwargs else None
                if dict_from:   # `def open(self, client, params): return client.messages.stream(**params)`: the callers' dict
                    site["dict_from"] = dict_from
                if fn is not None and (follow or kwargs or dict_from) and not fn.name.startswith("test"):
                    site["params_followed"] = sorted(follow)
                    wrappers.append((m, fn, call, api, how, site))
            except RecursionError:
                continue
    SENDERS.clear()
    LIVE_DEFS.clear()
    from ...discover.base import is_test_path
    for rel, src in texts.items():
        if not is_test_path(rel):
            for name in re.findall(r"^\s*(?:async\s+)?def\s+(\w+)", src, re.M):
                LIVE_DEFS[name] = LIVE_DEFS.get(name, 0) + 1
    for sm, sfn in {(id(x[1]), x[0].rel): (x[0], x[1]) for x in seeds if x[1] is not None}.values():
        if not is_test_path(sm.rel) and sm.class_of(sfn) is not None:
            SENDERS[sfn.name] = SENDERS.get(sfn.name, 0) + 1
    for _ in range(3):      # a wrapper that hands its keyword arguments on to another (two or three hops)
        relays: list = []
        out += _callers_all(repo, texts, wrappers, defs, max_callers, relays)
        wrappers = relays
        if not wrappers:
            break
    try:
        _far(repo, texts, defs, seeds)
    except RecursionError:
        pass
    if sends:
        out += _system_sites_all(repo, texts, {(s["file"], s["symbol"]) for s in out if s.get("api") != "prompt" and
                                               (not s.get("via") or _reads_head(s.get("_msgs") or []))})
    return out


def _class_asks_structure(m: _Mod, fn, call: ast.Call) -> bool:
    """A body handed in to the method that posts it (`_make_request(self, data)`), built by methods of the same class that
    ask for structured output (`data["response_format"] = {...json_schema...}`): read from the class's own lines."""
    if fn is None:
        return False
    r = Render(m, fn, call.lineno)
    body, ps = (_payload(r, call) if call.args or any(k.arg in ("json", "data", "body", "content") for k in call.keywords) else None), \
        set(_params(fn)) - {"self", "cls"}
    handed = isinstance(body, ast.Name) and body.id in ps
    for k in call.keywords if not handed else []:      # `client.converse(**kw)`, kw's fields read from a dict handed in
        vals = list(_dict_fields(r, k.value).values()) if k.arg is None else [k.value]
        handed = handed or any(isinstance(n, ast.Name) and n.id in ps and re.search(rf"\b{n.id}\s*(\.get\(|\[)", ast.unparse(v))
                               for v in vals for n in _walk(v))
    if not handed:
        return False
    cls = m.class_of(fn)
    if cls is None:
        return False
    lines = m.src.splitlines()[cls.lineno - 1:getattr(cls, "end_lineno", cls.lineno)]
    return any(J.asks_structure(lines, i) for i in range(len(lines)))


def _reads_head(msgs: list) -> bool:
    """A wrapper's caller whose request reads written text in its head (the system prompt it hands the wrapper)."""
    return any(msg.head and any(p.kind == P.LIT for p in msg.parts) for msg in msgs)


def _kwargs_through(fn, call: ast.Call) -> str:
    """The name of `fn`'s `**kwargs` when the call hands them all on (`client.messages.create(**kwargs)`), else ''."""
    if fn is None or fn.args.kwarg is None:
        return ""
    name = fn.args.kwarg.arg
    return name if any(k.arg is None and isinstance(k.value, ast.Name) and k.value.id == name for k in call.keywords) else ""


def _dict_through(fn, call: ast.Call):
    """(name, position) of a parameter of `fn` that the call spreads as its keywords (`**params`, or `**fit(method, params)`
    through a helper that filters it): the request is the dict the callers hand in. None otherwise."""
    if fn is None:
        return None
    names = [a.arg for a in fn.args.posonlyargs + fn.args.args if a.arg not in ("self", "cls")]
    for k in call.keywords:
        if k.arg is not None:
            continue
        v = k.value
        cands = [v] if isinstance(v, ast.Name) else [a for a in v.args if isinstance(a, ast.Name)] if isinstance(v, ast.Call) else []
        hit = [c.id for c in cands if c.id in names]
        if len(hit) == 1:
            return hit[0], names.index(hit[0])
    return None


def _head_params(msgs: list[P.Message], used: set[str]) -> set[str]:
    """Parameters that give the head of the request (tools, the system prompt) or the whole message list: the prompt is
    then written by the callers."""
    got = set()
    for msg in msgs:
        for p in msg.parts:
            if p.kind == P.VAR and (msg.head or msg.role == "history"):
                got |= {u for u in used if re.match(rf"^{re.escape(u)}\b", p.text)}
    return got


USER_KW = re.compile(r"^(?:prompt|user_?prompt|user_?message|user_?content|user_?input)$")


def _system_sites(repo: Repo, texts: dict, taken: set) -> list[dict]:
    """System prompts where the code writes them, away from the request (handed on in a request object, a framework's
    agent, a message list built elsewhere): `system=` / `instructions=` arguments, `{"role": "system", ...}` messages,
    `SystemMessage(...)`, and assignments to a name like `system_prompt`. Each is read like a request's head."""
    out, seen = [], set()
    for rel, src in texts.items():
        if not re.search(r"system|instructions", src):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for n in _walk(m.tree):
            expr, how = None, ""
            if isinstance(n, ast.Call):
                for k in n.keywords:
                    if k.arg and SYSTEM_KW.match(k.arg):
                        expr, how = k.value, f"{k.arg}="
                f = n.func
                if isinstance(f, ast.Name) and f.id == "SystemMessage" and (n.args or n.keywords):
                    expr, how = (n.args[0] if n.args else n.keywords[0].value), "SystemMessage"
            elif isinstance(n, ast.Dict):
                d = {k.value: v for k, v in zip(n.keys, n.values) if isinstance(k, ast.Constant)}
                role = d.get("role")
                if isinstance(role, ast.Constant) and role.value in ("system", "developer") and "content" in d:
                    expr, how = d["content"], f"role {role.value}"
            elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                if n.value is not None and any(SYSTEM_NAME.match(ast.unparse(t)) for t in tgts):
                    expr, how = n.value, ast.unparse(tgts[0])
            if expr is None:
                continue
            fn = m.func_of(n)
            if (rel, _symbol(m, fn)) in taken and fn is not None:
                continue        # read with the request this function sends
            if isinstance(expr, ast.Constant) and expr.value is None:
                continue
            fn = m.func_of(n)
            if fn is not None and fn.name.startswith("test"):
                continue
            try:
                r = Render(m, fn, n.lineno + (1 if isinstance(n, (ast.Assign, ast.AnnAssign)) else 0))
                parts = r.text(expr)
            except RecursionError:
                continue
            if not any(p.kind == P.LIT for p in parts) or isinstance(expr, ast.Name) and fn is not None and r._writes(expr.id):
                continue        # a name assigned above: that assignment is its own site
            sig = (rel, _symbol(m, fn), tuple((p.kind, len(p.text)) for p in parts))
            if sig in seen:
                continue
            seen.add(sig)
            msgs = [P.Message("system", parts)]
            user = next((k.value for k in n.keywords if k.arg and USER_KW.match(k.arg)), None) if isinstance(n, ast.Call) else None
            if user is not None:
                try:
                    msgs.append(P.Message("user", r.text(user)))     # the user text handed beside it: read for the prefix cache
                except RecursionError:
                    pass
            req = {"msgs": msgs, "model": "", "cap": None, "cap_key": "", "cap_given": False, "structured": [],
                   "stream": False, "thinking": [], "cache_control": "cache_control" in (ast.get_source_segment(m.src, fn) or "" if fn else "")}
            site = _site(m, fn, n, "prompt", how, req)
            site["usage"] = {}
            out.append(site)
    return out


def _site(m: _Mod, fn, call: ast.Call, api: str, how: str, req: dict, via: dict | None = None, at=None) -> dict:
    line = (at or call).lineno
    code = (m.src.splitlines()[line - 1] if line - 1 < len(m.src.splitlines()) else "").strip()[:200]
    provider = req.get("provider") or ("anthropic" if api == "anthropic" else "google" if api == "gemini" else "openai-compatible")
    return {"file": m.rel, "line": line, "end_line": getattr(at or call, "end_lineno", line), "language": "python", "symbol": _symbol(m, fn),
            "function": fn.name if fn is not None else "", "text": f"{code}|{via.get('file') if via else ''}", "code": code, "api": api,
            "provider": provider, "how": how, "model": req["model"], "cap": req["cap"], "cap_key": req["cap_key"], "cap_given": req["cap_given"],
            "structured": req["structured"], "stream": req["stream"], "thinking": req["thinking"], "thinking_off": req.get("thinking_off", False),
            "cache_control": req["cache_control"],
            "usage": _usage(m, fn, call) if via is None else (via.get("usage") or {}), "parts": P.describe(req["msgs"]),
            "_msgs": req["msgs"], "_schema": req.get("schema"), **({"via": {k: v for k, v in via.items() if k != "usage"}} if via else {})}


def _callers(repo: Repo, texts: dict, wrappers: list[tuple], defs: dict, max_callers: int, relays: list | None = None) -> list[dict]:
    """Each caller of a wrapper (a function that sends a request whose system prompt or message list it is handed) is a
    site: its arguments read in its own function, in place of the wrapper's parameters (one call up). A wrapper that only
    hands its keyword arguments on (`**kwargs`) is read from its caller's own keywords; a caller that hands its keyword
    arguments on in turn is not a site but a wrapper of the next round (`relays`)."""
    if not wrappers:
        return []
    names = {w[1].name for w in wrappers}
    out = []
    count: dict = {}
    for rel, src in texts.items():
        if not any(n in src for n in names):
            continue
        m = repo.mod(rel)
        if m is None:
            continue
        for call in _walk(m.tree):
            if not isinstance(call, ast.Call):
                continue
            f = call.func
            nm = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if nm not in names:
                continue
            for wm, wfn, wcall, api, how, wsite in wrappers:
                if wfn.name != nm or (wm is m and m.func_of(call) is wfn) or count.get(id(wfn), 0) >= max_callers:
                    continue
                if not _tied(m, call, wm, wfn, defs):
                    continue
                fn = m.func_of(call)
                cr = Render(m, fn, call.lineno)
                send = wsite.get("send") or {"file": wm.rel, "line": wsite["line"], "function": wfn.name}
                if wsite.get("dict_from"):
                    pname, pos = wsite["dict_from"]
                    arg = next((k.value for k in call.keywords if k.arg == pname), None)
                    pos_args = [a for a in call.args if not isinstance(a, ast.Starred)]
                    arg = arg if arg is not None else pos_args[pos] if pos < len(pos_args) else None
                    if arg is None:
                        continue
                    as_kw = ast.Call(func=call.func, args=[], keywords=[ast.keyword(arg=None, value=arg)])
                    ast.copy_location(as_kw, call)
                    as_kw.end_lineno, as_kw.end_col_offset = call.end_lineno, call.end_col_offset
                    m.parents[as_kw] = m.parents.get(call)
                    try:
                        req = _request(cr, m, as_kw, api, how)
                    except RecursionError:
                        continue
                    via = {**send, "usage": P.from_wrapper(_usage(m, fn, call), wsite.get("usage") or {})}
                    site = _site(m, fn, call, api, how, req, via=via)
                    site.update(params_used=sorted(cr.used))
                    out.append(site)
                    count[id(wfn)] = count.get(id(wfn), 0) + 1
                    continue
                if wsite.get("kwargs_from"):
                    onward = _kwargs_through(fn, call)
                    if onward and relays is not None and fn is not None and not fn.name.startswith("test"):
                        relays.append((m, fn, call, api, how, {**wsite, "kwargs_from": onward, "send": send,
                                                                "usage": P.from_wrapper(_usage(m, fn, call), wsite.get("usage") or {})}))
                        count[id(wfn)] = count.get(id(wfn), 0) + 1
                        continue
                    try:
                        req = _request(cr, m, call, api, how)
                    except RecursionError:
                        continue
                    via = {**send, "usage": P.from_wrapper(_usage(m, fn, call), wsite.get("usage") or {})}
                    site = _site(m, fn, call, api, how, req, via=via)
                    site.update(params_used=sorted(cr.used))
                    out.append(site)
                    count[id(wfn)] = count.get(id(wfn), 0) + 1
                    continue
                names_ = [a.arg for a in wfn.args.posonlyargs + wfn.args.args if a.arg not in ("self", "cls")]
                bind = {n: cr.text(a) for n, a in zip(names_, call.args) if not isinstance(a, ast.Starred)}
                bind.update({k.arg: cr.text(k.value) for k in call.keywords if k.arg})
                names_all = [a.arg for a in wfn.args.posonlyargs + wfn.args.args]
                d = dict(zip(names_all[len(names_all) - len(wfn.args.defaults):], wfn.args.defaults))
                d.update({a.arg: v for a, v in zip(wfn.args.kwonlyargs, wfn.args.kw_defaults) if v is not None})
                for name in wsite["params_used"]:
                    if name not in bind and name in d:     # not passed: the wrapper's default
                        bind[name] = Render(wm, None, 10**9).text(d[name])
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") or \
                        isinstance(f, ast.Attribute) is False:
                    pass
                handed = {k.arg: k.value for k in call.keywords if k.arg}
                handed.update({n: a for n, a in zip(names_, call.args) if not isinstance(a, ast.Starred)})
                bind_msgs = {}
                for k, v in handed.items():     # a message list built by the caller, read with its roles
                    if k in wsite.get("params_followed", []) and isinstance(v, (ast.Name, ast.List, ast.Tuple, ast.BinOp)):
                        got = cr.messages(v)
                        if any(msg.role != "history" for msg in got):
                            bind_msgs[k] = got
                        bind[k] = [p for msg in got for p in msg.parts]
                r = Render(wm, wfn, wcall.lineno, bind)
                r.bind_msgs = bind_msgs
                r.bind_ast = {n: (cr, a) for n, a in zip(names_, call.args) if not isinstance(a, ast.Starred)}
                r.bind_ast.update({k.arg: (cr, k.value) for k in call.keywords if k.arg})
                try:
                    req = _request(r, wm, wcall, api, how)
                except RecursionError:
                    continue
                wu = wsite.get("usage") or {}
                use = _usage(m, fn, call, bool(wu.get("returns_text"))) if wu.get("returns_reply") or wu.get("returns_text") or not wu.get("text_used") else wu
                if wu.get("returns_text") and not isinstance(_stmt_of(m, call), ast.Expr):
                    use = {**use, "text_used": True}        # the wrapper hands back the reply's text: the caller uses it
                use = P.from_wrapper(use, wu)      # a check or a parse in the wrapper is the caller's too
                via = {"file": wm.rel, "line": wsite["line"], "function": wfn.name, "usage": use}
                site = _site(m, fn, wcall, api, how, req, via=via, at=call)
                site.update(file=m.rel, symbol=_symbol(m, fn), function=fn.name if fn is not None else "", params_used=sorted(cr.used))
                out.append(site)
                count[id(wfn)] = count.get(id(wfn), 0) + 1
    return out


def _tied(m: _Mod, call: ast.Call, wm: _Mod, wfn, defs: dict) -> bool:
    """A call names the wrapper without a guess: in the same file, imported from its file, `self.name(...)` in the same
    class, or `x.name(...)` when only one function of the repository has that name."""
    f = call.func
    if isinstance(f, ast.Name):
        if m is wm:
            return f.id in wm.funcs and wm.funcs[f.id] is wfn
        got = m.imported(f.id)
        return bool(got and got[0] == wm.rel and got[1] == wfn.name)
    if isinstance(f, ast.Attribute):
        if isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
            wc, cc = wm.class_of(wfn), m.class_of(call)
            if wc is None or cc is None:
                return False
            # the same class, or a base class's template method calling the hook a subclass implements (`self._send(req)`)
            return wc is cc and m is wm or any((b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "") == cc.name
                                               for b in wc.bases)
        if wm.class_of(wfn) is None and isinstance(f.value, ast.Name):
            got = m.imported(f.value.id)
            if got and got[0] == wm.rel and not got[1]:
                return True
        if defs.get(f.attr, 0) == 1:
            return True
        # `llm.complete(messages)` on a value named for a model client (a parameter, a field): the one function of that name
        # in the repository that sends a model request, when no other function of that name outside tests sends one
        # (protocols, routers, fakes of the same name do not)
        recv = ast.unparse(f.value).split(".")[-1]
        return bool(MODEL_RECV.search(recv)) and wm.class_of(wfn) is not None and \
            (SENDERS.get(f.attr, 0) == 1 or SENDERS.get(f.attr, 0) == 0 and LIVE_DEFS.get(f.attr, 0) == 1)
    return False


# A receiver named for a model client: `llm`, `self.llm_client`, `provider`, `chat_model`, `ai`, `model`.
MODEL_RECV = re.compile(r"(?i)^_*(\w*_)?(llm|llms|lm|model|chat_?model|client|ai|provider|backend|engine|chat|gpt|claude|gemini|"
                        r"openai|anthropic|bedrock|completer|generator)(_\w*)?$")
SENDERS: dict = {}      # function name -> how many functions of that name, outside tests, send a model request
LIVE_DEFS: dict = {}    # function name -> how many functions of that name outside tests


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

NOT_VALUE = re.compile(r"^(json\.dumps|len|str\(e\)|repr|isinstance|logger\.\w+|logging\.\w+|print)\s*\(|Error\(|Exception\(")
PARSES = re.compile(r"json\.loads|\bloads\(|model_validate_json|parse_raw|json_repair|repair_json|orjson\.loads|ujson\.loads|json5\.loads")
PARSE_NAME = re.compile(r"(?i)json|parse|extract|decode|load")


def _far(repo: Repo, texts: dict, defs: dict, seeds: list) -> None:
    """Parses of a reply's text in functions that get it back through any number of calls (replyflow.follow), put on the
    request sites they read as `far_json` (as go_extract._far). A call is tied to a function as the hops tie it, or by the
    class of the value it is called on (`agent = Agent(...); agent.run()`, `self.llm = Llm()`)."""
    fns, sd = {}, {}
    for i, (m, fn, call, site) in enumerate(seeds):
        if fn is None or fn.name.startswith("test"):
            continue
        if not (site["usage"].get("returns_reply") or _reply_names(m, fn, call)[1]):
            continue
        k = (m.rel, fn.lineno, fn.col_offset)
        fns[k] = (m, fn)
        sd.setdefault(k, set()).add(i)
    if not sd:
        return
    calls_of, nodes, memo = {}, {}, {}

    def calls_in(m):
        if m.rel not in calls_of:
            calls_of[m.rel] = [(c.func.attr if isinstance(c.func, ast.Attribute) else c.func.id if isinstance(c.func, ast.Name) else "", c)
                               for c in _walk(m.tree) if isinstance(c, ast.Call)]
        return calls_of[m.rel]

    def callers(k):
        m0, f0 = fns[k]
        out = []
        for rel, src in texts.items():
            if f0.name + "(" not in src:
                continue
            m = repo.mod(rel)
            if m is None:
                continue
            for nm, call in calls_in(m):
                if nm != f0.name:
                    continue
                fn = m.func_of(call)
                if fn is None or fn is f0 or not (_tied(m, call, m0, f0, defs) or _typed_tie(m, fn, call, m0, f0)):
                    continue
                ck, cl = (m.rel, fn.lineno, fn.col_offset), (m.rel, call.lineno, call.col_offset)
                fns[ck], nodes[cl] = (m, fn), (m, call)
                out.append((ck, cl))
        return out

    def flow(k, cl):
        if (k, cl) not in memo:
            m, fn = fns[k]
            memo[(k, cl)] = _reply_names(m, fn, nodes[cl][1])
        return memo[(k, cl)]

    def parses(k, cl):
        m, fn = fns[k]
        got = _far_parse(m, fn, nodes[cl][1], flow(k, cl)[0])
        return [got] if got else []

    for p in RF.follow(sd, callers, lambda k, cl: flow(k, cl)[1], parses):
        for i in p.pop("requests"):
            site = seeds[i][3]
            js = (site.get("usage") or {}).get("json") or {}
            if (js.get("file"), js.get("line")) != (p["file"], p["line"]):
                site.setdefault("far_json", []).append(p)


def _class_named(m: _Mod, e):
    """(module, class) a constructor call names: `Agent(...)`, `mod.Agent(...)`, `await Agent.create(...)`."""
    if isinstance(e, ast.Await):
        e = e.value
    if not isinstance(e, ast.Call):
        return None
    f = e.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.attr in ("create", "from_config", "from_env", "build"):
        f = f.value
    if isinstance(f, ast.Name):
        if f.id in m.classes:
            return m, m.classes[f.id]
        got = m.imported(f.id)
        other = m.repo.mod(got[0]) if got and got[1] else None
        if other is not None and got[1] in other.classes:
            return other, other.classes[got[1]]
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        got = m.imported(f.value.id)
        other = m.repo.mod(got[0]) if got and not got[1] else None
        if other is not None and f.attr in other.classes:
            return other, other.classes[f.attr]
    return None


def _typed_tie(m: _Mod, fn, call: ast.Call, wm: _Mod, wfn) -> bool:
    """`x.name(...)` where x was made by the wrapper's class (a local, or `self.x` set in the caller's class) or is
    annotated with it."""
    f = call.func
    cls = wm.class_of(wfn)
    if cls is None or not isinstance(f, ast.Attribute):
        return False
    v = f.value
    made = []
    if isinstance(v, ast.Call):
        made.append(v)
    elif isinstance(v, ast.Name):
        for n in _walk(fn):
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == v.id for t in n.targets):
                made.append(n.value)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == v.id:
                made.append(ast.Call(func=n.annotation, args=[], keywords=[]))
        for a in fn.args.args + fn.args.kwonlyargs:
            if a.arg == v.id and a.annotation is not None:
                made.append(ast.Call(func=a.annotation, args=[], keywords=[]))
    elif isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name) and v.value.id == "self":
        own = m.class_of(fn)
        for n in _walk(own) if own is not None else []:
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == v.attr and isinstance(t.value, ast.Name)
                                                 and t.value.id == "self" for t in n.targets):
                made.append(n.value)
            elif isinstance(n, ast.AnnAssign) and (isinstance(n.target, ast.Attribute) and n.target.attr == v.attr or
                                                   isinstance(n.target, ast.Name) and n.target.id == v.attr and m.parents.get(n) is own):
                made.append(ast.Call(func=n.annotation, args=[], keywords=[]))
    for e in made:
        got = _class_named(m, e)
        if got is not None and got[0] is wm and got[1] is cls:
            return True
    return False


def _taint_target(t, names: dict) -> None:
    if isinstance(t, ast.Name):
        names[t.id] = None
    elif isinstance(t, (ast.Tuple, ast.List)):
        for x in t.elts:
            _taint_target(x, names)
    elif isinstance(t, ast.Starred):
        _taint_target(t.value, names)
    elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
        cur = names.get(t.value.id, set())
        if cur is not None:
            names[t.value.id] = cur | {t.attr}
    elif isinstance(t, ast.Subscript):
        _taint_target(t.value, names)


def _mentions(m: _Mod, e, names: dict) -> bool:
    """`e` reads one of `names` (None: the whole value; a set: the fields that hold the reply)."""
    for n in _walk(e):
        if isinstance(n, ast.Name) and n.id in names:
            flds = names[n.id]
            if flds is None:
                return True
            p = m.parents.get(n)
            if not (isinstance(p, ast.Attribute) and p.value is n) or p.attr in flds:
                return True
    return False


def _assigns(n):
    """(targets, value) of an assignment-like statement: =, annotated, augmented, for, with ... as."""
    if isinstance(n, ast.Assign):
        return n.targets, n.value
    if isinstance(n, (ast.AnnAssign, ast.AugAssign)):
        return [n.target], n.value
    if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
        return [n.target], n.iter
    if isinstance(n, ast.withitem):
        return ([n.optional_vars] if n.optional_vars is not None else []), n.context_expr
    if isinstance(n, ast.NamedExpr):
        return [n.target], n.value
    return [], None


def _reply_names(m: _Mod, fn, call) -> tuple[dict, bool]:
    """The names that hold the value `call` returns in `fn` (set from it, then from them: locals, attributes, tuples; not
    through an error or a dump), and whether `fn` returns one of them."""
    names: dict = {}
    st = _stmt_of(m, call)
    if isinstance(st, ast.Return):
        return names, m.func_of(st) is fn
    for n in _walk(st):
        ts, v = _assigns(n)
        if v is not None and any(x is call for x in _walk(v)):
            for t in ts:
                if isinstance(t, ast.Tuple) and isinstance(v, ast.Tuple) and len(t.elts) == len(v.elts):
                    for tt, vv in zip(t.elts, v.elts):
                        if any(x is call for x in _walk(vv)):
                            _taint_target(tt, names)
                else:
                    _taint_target(t, names)
    if not names:
        return names, False
    stmts = [n for n in _walk(fn) if _assigns(n)[1] is not None and getattr(n, "lineno", getattr(_assigns(n)[1], "lineno", 0)) >= call.lineno]
    for _ in range(8):
        before = {k: (None if v is None else set(v)) for k, v in names.items()}
        for n in stmts:
            ts, v = _assigns(n)
            if v is not None and not NOT_VALUE.search(ast.unparse(v)) and _mentions(m, v, names):
                for t in ts:
                    _taint_target(t, names)
        if names == before:
            break
    rets = False
    for r in _walk(fn):
        if not isinstance(r, ast.Return) or r.value is None or r.lineno < call.lineno or m.func_of(r) is not fn:
            continue
        vals = r.value.elts if isinstance(r.value, ast.Tuple) else [r.value]
        if any(not NOT_VALUE.search(ast.unparse(v)) and _mentions(m, v, names) for v in vals):
            rets = True
    return names, rets


def _asks_model(m: _Mod, f) -> bool:
    """A function of the repository that sends a model request itself (`get_json_portrait(text)` asks a model for JSON):
    handing it the reply is another request, not a parse."""
    got = _repo_def(m, f)
    if got is None:
        return False
    hm, hfn = got
    key = (hm.rel, hfn.lineno)
    if key not in _ASKS:
        _ASKS[key] = False
        try:
            _ASKS[key] = any(isinstance(n, ast.Call) and (_api_name(hm, n) or _lc_site(hm, n)) for n in _walk(hfn))
        except RecursionError:
            pass
    return _ASKS[key]


_ASKS: dict = {}


def _parse_helper(m: _Mod, f) -> bool:
    """A function of the repository named for parsing whose body parses JSON (`parse_response(text)`)."""
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if not PARSE_NAME.search(name):
        return False
    got = _repo_def(m, f)
    return got is not None and bool(PARSES.search(ast.get_source_segment(got[0].src, got[1]) or ""))


def _bad(m: _Mod, fn, n) -> str:
    """What a failed parse at `n` does: `fails` (no handler, or one that raises), `default` (a handler that goes on)."""
    tries = [a for a in m.chain(n) if isinstance(a, ast.Try) and any(n in _walk(b) for b in a.body)]
    tries = [t for t in tries if fn in m.chain(t)]
    if not tries:
        return "fails"
    return "fails" if any(isinstance(x, ast.Raise) for h in tries[0].handlers for x in _walk(h)) else "default"


def _far_parse(m: _Mod, fn, call, names: dict) -> dict | None:
    """The first parse as JSON of a value named in `names` after `call` in `fn` (a JSON reader, or a helper of the
    repository named for parsing that parses), as jsontext.info with function, on_bad and src; None if none."""
    lines = m.src.splitlines()
    for n in sorted((x for x in _walk(fn) if isinstance(x, ast.Call) and getattr(x, "lineno", 0) >= call.lineno and x is not call),
                    key=lambda x: (x.lineno, x.col_offset)):
        args = list(n.args) + [k.value for k in n.keywords]
        arg = next((a for a in args if any(x is call for x in _walk(a)) or _mentions(m, a, names)), None)
        if arg is None:
            continue
        callee = ast.unparse(n.func)
        if not (J.is_json_call(callee) or _parse_helper(m, n.func)) or _asks_model(m, n.func):
            continue
        before = "\n".join(lines[fn.lineno - 1:n.lineno - 1])
        got = J.info(m.rel, n.lineno, ast.unparse(arg), before, "", callee)
        if got is None:
            continue
        return {**got, "function": fn.name, "symbol": _symbol(m, fn), "on_bad": _bad(m, fn, n),
                "src": {"file": m.rel, "line": call.lineno}}
    return None
