"""Discovery of the setup kind (Python, `ast`; nothing is imported or run): an object built, or a config file parsed, inside
a function, where one build per process would serve every call.

What is found (`what`):
  pydantic.TypeAdapter             TypeAdapter(T)
  jinja2.Template                  Template(src); Environment(...).from_string(src)  (jinja2.Environment.from_string)
  jinja2.Environment               Environment(loader=...) built per call: its template cache is lost each time
  jsonschema.validator             Draft*Validator(schema), validator_for(schema)(schema)
  jsonschema.validate              jsonschema.validate(instance, schema): checks the schema and builds a validator each call
  string.Template                  Template(src)
  file.json|yaml|toml|ini          json.load / yaml.safe_load / tomllib.load / configparser.read of a fixed path
  settings                         a pydantic-settings class of the same file constructed (reads the environment each time)
  <model loader>                   tiktoken.get_encoding, onnxruntime.InferenceSession, AutoTokenizer.from_pretrained (a stand-in
                                   of the same class in the exec container: a lower bound); torch-sized loaders are flagged

Level a replays only a shape: the literal's size and tag counts (a template), the property count and depth (a schema), a
type made of builtins (a TypeAdapter), the size and format of the file (never its content). A build whose argument is the
repository's own class or a value defined elsewhere waits for a lifted snippet (`exec_level`); one whose argument is a
parameter varies per call (`varies`). Set aside: module level, on `self`, behind a guard, in a cached or start-up function,
returned by a factory (the calls kind's client rules).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ...discover.base import read_text
from ..calls.extract import _Aliases, _canon, _py_client_aside, _py_loop_kind
from ..standin_builds import MODEL_LOADERS, STAND_IN

TRIGGER = re.compile(r"TypeAdapter|jinja2|Template|jsonschema|Validator|json\.load\(|yaml|tomllib|toml|configparser|ConfigParser|BaseSettings|"
                     r"tiktoken|onnxruntime|transformers|sentence_transformers|spacy|whisper")
SCHEMA_VALIDATORS = re.compile(r"^jsonschema\.(validators\.)?(Draft\d+Validator|Draft\d{6}Validator|Validator)$")
TYPE_NAMES = {"int", "str", "float", "bool", "bytes", "Any", "None", "list", "dict", "tuple", "set", "List", "Dict", "Tuple", "Set",
              "Sequence", "Mapping", "Optional", "Union"}
FILE_EXT = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini", ".cfg": "ini", ".conf": "ini"}


ONE_OFF_FN = re.compile(r"(?i)download|install|export|convert|save_|warm_?up|preload|prefetch")


def _until(ancestors, fn):
    for a in ancestors:
        if a is fn:
            return
        yield a


def _type_spec(e):
    """A TypeAdapter argument made only of builtins and typing names -> its structure, else None."""
    if isinstance(e, ast.Constant) and e.value is None:
        return "None"
    if isinstance(e, ast.Name) and e.id in TYPE_NAMES:
        return e.id
    if isinstance(e, ast.Attribute) and e.attr in TYPE_NAMES and isinstance(e.value, ast.Name) and e.value.id == "typing":
        return e.attr
    if isinstance(e, ast.Subscript):
        head = _type_spec(e.value)
        if not isinstance(head, str):
            return None
        sl = e.slice
        args = sl.elts if isinstance(sl, ast.Tuple) else [sl]
        specs = [_type_spec(a) for a in args]
        return None if any(s is None for s in specs) else [head, *specs]
    if isinstance(e, ast.BinOp) and isinstance(e.op, ast.BitOr):
        a, b = _type_spec(e.left), _type_spec(e.right)
        return None if a is None or b is None else ["Union", a, b]
    return None


def _template_shape(src: str) -> dict:
    return {"chars": len(src), "vars": max(1, len(re.findall(r"\{\{|\$\{?\w", src))), "blocks": len(re.findall(r"\{%\s*for\b", src))}


def _schema_shape(d) -> dict | None:
    if not isinstance(d, dict):
        return None

    def depth(x):
        if isinstance(x, dict):
            return 1 + max([depth(v) for v in x.values()] or [0])
        if isinstance(x, list):
            return max([depth(v) for v in x] or [0])
        return 0
    props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
    return {"props": max(1, min(len(props), 200)), "depth": max(1, min((depth(props) - 1) // 2 + 1, 6))}


def _const_str(e, consts: dict) -> str | None:
    if isinstance(e, ast.Constant) and isinstance(e.value, str):
        return e.value
    if isinstance(e, ast.Name) and isinstance(consts.get(e.id), str):
        return consts[e.id]
    return None


def _literal_dict(e, consts: dict):
    try:
        v = ast.literal_eval(e)
        return v if isinstance(v, dict) else None
    except (ValueError, SyntaxError, TypeError, RecursionError):
        pass
    if isinstance(e, ast.Name) and isinstance(consts.get(e.id), dict):
        return consts[e.id]
    return None


def _path_of(e, consts: dict, rel: str):
    """A fixed path: a literal, a module constant, os.path.join(dirname(__file__), 'x'), Path(__file__).parent / 'x'.
    Returns the path relative to the repository (best effort) or None."""
    s = _const_str(e, consts)
    if s is not None:
        return s
    txt = ast.unparse(e)
    if "__file__" in txt:
        parts = [c.value for c in ast.walk(e) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
        if parts:
            ups = txt.count(".parent") + txt.count("dirname(") - 1
            base = Path(rel).parent
            for _ in range(max(ups, 0)):
                base = base.parent
            return str(base.joinpath(*parts))
    if isinstance(e, ast.Call) and getattr(e.func, "id", getattr(e.func, "attr", "")) in ("Path", "PurePath") and e.args:
        return _path_of(e.args[0], consts, rel)
    return None


def python_sites(root: Path, files: list[str]) -> list[dict]:
    from ... import filecache
    out: list[dict] = []
    # the one thing a file's sites read outside it: the size of a file its code parses (looked up again before reuse)
    probes = {"setup.file_facts": lambda rel, path: _file_facts(Path(root), rel, path)}

    def one(rel: str, src: str) -> list[dict]:
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            return []
        try:
            return _file(Path(root), rel, src, tree)
        except RecursionError:
            return []

    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        out.extend(filecache.cached("setup.py.file", rel, src, lambda rel=rel, src=src: one(rel, src), probes=probes))
    return out


def _file(root: Path, rel: str, src: str, tree) -> list[dict]:
    al = _Aliases(tree)
    lines = src.splitlines()
    consts: dict = {}
    for st in tree.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            try:
                consts[st.targets[0].id] = ast.literal_eval(st.value)
            except (ValueError, SyntaxError, TypeError, RecursionError):
                pass
    settings_classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)
                        and any("BaseSettings" in ast.unparse(b) for b in n.bases)}
    parents: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parents[c] = p

    def chain(n):
        p = parents.get(n)
        while p is not None:
            yield p
            p = parents.get(p)

    def func_of(n):
        for a in chain(n):
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return a
        return None

    def sym_of(fn):
        names = [fn.name]
        for a in chain(fn):
            if isinstance(a, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.append(a.name)
                break
        return ".".join(reversed(names))

    def loop_of(n, fn):
        for a in chain(n):
            if a is fn:
                return ""
            if isinstance(a, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                return _py_loop_kind(a)
        return ""

    params_of: dict = {}

    def varies(e, fn) -> bool:
        if fn not in params_of:
            params_of[fn] = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs if a.arg not in ("self", "cls")}
        return any(isinstance(x, ast.Name) and x.id in params_of[fn] for x in ast.walk(e))

    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = _canon(al.resolve(n.func))
        what, shape, lib, state = "", {}, "", "replay"
        arg = n.args[0] if n.args else None
        schema = None
        f = n.func
        if name == "pydantic.TypeAdapter" and arg is not None:
            what, lib = "pydantic.TypeAdapter", "pydantic"
            spec = _type_spec(arg)
            shape = {"type": spec, "items": 20} if spec is not None else {}
            state = "replay" if spec is not None else "snippet"
        elif name == "jinja2.Template" and arg is not None:
            what, lib = "jinja2.Template", "jinja2"
            s = _const_str(arg, consts)
            shape, state = (_template_shape(s), "replay") if s is not None else ({}, "snippet")
        elif isinstance(f, ast.Attribute) and f.attr == "from_string" and isinstance(f.value, ast.Call) \
                and _canon(al.resolve(f.value.func)) == "jinja2.Environment" and arg is not None:
            what, lib = "jinja2.Environment.from_string", "jinja2"
            s = _const_str(arg, consts)
            shape, state = (_template_shape(s), "replay") if s is not None else ({}, "snippet")
        elif name == "jinja2.Environment" and any(k.arg == "loader" for k in n.keywords) and not \
                (isinstance(parents.get(n), ast.Attribute) and parents[n].attr == "from_string"):
            what, lib, state = "jinja2.Environment", "jinja2", "snippet"
        elif (SCHEMA_VALIDATORS.match(name) or name == "jsonschema.validate") and (n.args or n.keywords):
            schema = arg if SCHEMA_VALIDATORS.match(name) else (n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "schema"), None))
            what, lib = ("jsonschema.validator" if SCHEMA_VALIDATORS.match(name) else "jsonschema.validate"), "jsonschema"
            d = _literal_dict(schema, consts) if schema is not None else None
            shape, state = (_schema_shape(d), "replay") if d is not None and _schema_shape(d) else ({}, "snippet")
            if d is None and schema is not None and isinstance(schema, ast.Name):
                state = "snippet"
        elif name == "string.Template" and arg is not None:
            what, lib = "string.Template", ""
            s = _const_str(arg, consts)
            shape, state = (_template_shape(s), "replay") if s is not None else ({}, "snippet")
        elif name in ("json.load", "yaml.safe_load", "yaml.load", "tomllib.load", "toml.load") and arg is not None:
            p = _opened_path(arg, n, consts, rel, al, parents)
            if p is None:
                continue
            fam = FILE_EXT.get(Path(p).suffix.lower()) or {"json.load": "json", "tomllib.load": "toml", "toml.load": "toml"}.get(name, "yaml")
            what, lib = f"file.{fam}", ("yaml" if fam == "yaml" else "")
            shape = {"path": p}
        elif isinstance(f, ast.Attribute) and f.attr == "read" and arg is not None and "configparser" in src.lower() \
                and isinstance(f.value, ast.Call) and _canon(al.resolve(f.value.func)).endswith("ConfigParser"):
            p = _path_of(arg, consts, rel)
            if p is None:
                continue
            what, lib, shape = "file.ini", "", {"path": p}
        elif isinstance(f, ast.Name) and f.id in settings_classes:
            what, lib, state = "settings", "", "snippet"
        elif name in MODEL_LOADERS:
            # a model, tokenizer or encoding loaded in the function: a stand-in of the same class (lower bound), or flagged
            what, lib = name, name.split(".")[0]
            state = "standin" if name in STAND_IN else "model_flag"
        if not what:
            continue
        fn = func_of(n)
        if fn is None:
            continue            # module level: built once
        built_from = schema if what.startswith("jsonschema") else arg       # the build's own argument (not the instance)
        if what not in ("settings", "jinja2.Environment") and not what.startswith(("file.", "tiktoken.")) and built_from is not None \
                and varies(built_from, fn):
            state = "varies"
        aside = _py_client_aside(n, fn, parents, chain, al)
        if what in MODEL_LOADERS and not aside:
            # a loader whose object is handed back (inside the returned value) or in a download / export step
            if any(isinstance(a, (ast.Return, ast.Yield)) for a in _until(chain(n), fn)):
                aside = "a factory: its callers decide how often it is built"
            elif ONE_OFF_FN.search(fn.name):
                aside = f"a download, export or warm-up step ({fn.name})"
        ln = n.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        loop = loop_of(n, fn)
        if what.startswith("file.") and shape.get("path"):
            from ... import filecache
            shape.update(filecache.probe("setup.file_facts", lambda r, p: _file_facts(root, r, p), rel, shape["path"]))
        expr = src_expr = ""
        if state == "snippet":
            # level b: the constructor as the code writes it (lifted with the class or constant it names, lift.py)
            expr = ast.unparse(n)[:2000]
            if what in ("jinja2.Template", "jinja2.Environment.from_string", "string.Template") and arg is not None:
                src_expr = ast.unparse(arg)[:500]
        out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                    "symbol": sym_of(fn), "function": fn.name, "scenario": "setup_per_call", "call": what, "what": what, "lib": lib,
                    "shape": shape, "state": state, "expr": expr, "source_expr": src_expr, "text": f"setup:{what}:{code}", "code": code, "in_function": True,
                    "in_async": isinstance(fn, ast.AsyncFunctionDef), "loop": "each" if loop == "each" else loop, "aside": aside})
    return out


def _opened_path(arg, n, consts, rel, al, parents):
    """The fixed path a parse reads: json.load(open(P)), json.load(f) inside `with open(P) as f`, yaml.safe_load(Path(P).read_text())."""
    if isinstance(arg, ast.Call) and getattr(arg.func, "id", "") == "open" and arg.args:
        return _path_of(arg.args[0], consts, rel)
    if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) and arg.func.attr in ("read_text", "read_bytes", "open"):
        return _path_of(arg.func.value, consts, rel)
    if isinstance(arg, ast.Name):
        p = parents.get(n)
        while p is not None:
            if isinstance(p, (ast.With, ast.AsyncWith)):
                for it in p.items:
                    if isinstance(it.optional_vars, ast.Name) and it.optional_vars.id == arg.id and isinstance(it.context_expr, ast.Call) \
                            and getattr(it.context_expr.func, "id", "") == "open" and it.context_expr.args:
                        return _path_of(it.context_expr.args[0], consts, rel)
            if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
                break
            p = parents.get(p)
    return None


def _file_facts(root: Path, rel: str, path: str) -> dict:
    """The file's size when it is in the repository (relative to the code's directory or the root): its size only, never its
    content. A `.env` file is never looked at."""
    if re.search(r"(^|/)\.env", path) or path.startswith("/"):
        return {"found": False}
    for base in (Path(rel).parent, Path(".")):
        p = (Path(root) / base / path)
        try:
            rp = p.resolve()
            if Path(root).resolve() in rp.parents and rp.is_file():
                return {"found": True, "bytes": rp.stat().st_size, "repo_path": str(rp.relative_to(Path(root).resolve()))}
        except OSError:
            continue
    return {"found": False}


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    try:
        return python_sites(Path(root), list((by_lang or {}).get("python") or []))
    except Exception as e:      # noqa: BLE001
        if log:
            log(f"setup: python extraction stopped ({type(e).__name__}: {e})")
        return []
