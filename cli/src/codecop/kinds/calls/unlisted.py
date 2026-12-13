"""A client or handle the tables do not list, built on every call (scenario `client_per_call`, Python `ast`): recognised
by its shape, not by its name.

  built in a function     and not kept: the calls kind's own rules set aside a client kept on the object or a global,
                          returned by a factory, built behind a guard, in a start-up or cached function
  from a package          the class is imported from a third-party package (not the standard library, not the repository)
  opened on a place       its argument is a path, a directory, a URL, a host or a model name: a persistent store, a
                          vector database, a model or tokenizer loader
  the same every call     that argument is not made from the function's parameters or locals (a constant, a setting, a
                          module-level value): one instance would serve every call

No stand-in exists for such a library: the site is reported with its evidence and never measured here.
"""

from __future__ import annotations

import ast
import re
import sys

from ..standin_builds import MODEL_LOADERS
from .extract import PY_CLIENTS, _canon, _py_client_aside

IO_KW = re.compile(r"(?i)^(path|persist_directory|persist_dir|db_path|database|db|uri|url|dsn|host|endpoint|base_url|location|"
                   r"model|model_name|model_id|model_path|model_name_or_path|index_path|storage_path|directory)$")
IO_NAME = re.compile(r"(?i)(path|dir|directory|url|uri|dsn|host|endpoint|model(_name|_id|_path)?)$")
IO_LITERAL = re.compile(r"^\w+://\S+$|^[\w.-]+/[\w.-]+$|\.(db|sqlite3?|bin|onnx|pt|gguf|faiss|index|lance)$")     # a URL, `org/model`, a store file
NOT_A_HANDLE = re.compile(r"(Error|Exception|URL|Url|Path|Config|Settings|Options|Request|Response|Field|Schema|Message)$")
FACTORIES = {"connect", "from_pretrained", "from_url", "load_model"}
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"typing_extensions"}
TRIGGER = re.compile(r"\b[A-Z]\w*\([^()]{0,200}\b(?:path|persist_dir\w*|db_path|database|db|uri|url|dsn|host|endpoint|base_url|location|"
                     r"model\w*|index_path|storage_path|directory)\s*=|\b[A-Z]\w*\(\s*[\"'][^\"'\n]*[/.]|\.(?:connect|from_pretrained|from_url|load_model)\(")


def py_unlisted_sites(sources: list[tuple], trees, repo_tops: set[str], skip: set[str] = frozenset()) -> list[dict]:
    """`sources`: (file, text) of every Python file; `trees`: the files already parsed (`.get(rel)`). A file's sites are kept
    per file (filecache.py); whether a name's package is the repository's own is a probe (asked again before reuse)."""
    from ... import filecache
    probes = {"calls.repo_top": lambda top: top in repo_tops}
    out: list[dict] = []
    for rel, src in sources:
        if not TRIGGER.search(src):
            continue
        out.extend(filecache.cached("calls.unlisted", rel, src, lambda rel=rel, src=src: _file(rel, src, trees.get(rel), repo_tops, skip),
                                    extra=sorted(skip), probes=probes))
    return out


def _file(rel: str, src: str, tree, repo_tops: set[str], skip) -> list[dict]:
    from ... import filecache
    from .extract import _Aliases
    out: list[dict] = []
    if tree is None:
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            return out
    al = _Aliases(tree)
    parents: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parents[c] = p
    lines = src.splitlines()

    def chain(n):
        p = parents.get(n)
        while p is not None:
            yield p
            p = parents.get(p)

    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = _canon(al.resolve(n.func))
        top, last = name.split(".")[0], name.split(".")[-1]
        if not name or "." not in name or top in STDLIB or name in PY_CLIENTS or name in skip or name in MODEL_LOADERS or \
                filecache.probe("calls.repo_top", lambda t: t in repo_tops, top):
            continue
        if not (last in FACTORIES or (last[:1].isupper() and not last.isupper())) or NOT_A_HANDLE.search(last):
            continue
        fn, names, nested = None, [], False
        for a in chain(n):
            if isinstance(a, ast.Lambda) and fn is None:
                nested = True
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = fn or a
                names.append(a.name)
            elif isinstance(a, ast.ClassDef):
                names.append(a.name)
        if fn is None or nested:
            continue
        arg = next((k.value for k in n.keywords if k.arg and IO_KW.match(k.arg)), None)
        if arg is None:
            arg = next((a for a in n.args[:2] if (isinstance(a, ast.Constant) and isinstance(a.value, str) and IO_LITERAL.search(a.value))
                        or (isinstance(a, (ast.Name, ast.Attribute)) and IO_NAME.search(a.attr if isinstance(a, ast.Attribute) else a.id))), None)
        if arg is None:
            continue
        own = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs if a.arg not in ("self", "cls")} | \
            {x.id for x in ast.walk(fn) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
        if any(isinstance(x, ast.Name) and x.id in own for a in list(n.args) + [k.value for k in n.keywords] for x in ast.walk(a)):
            continue            # made from what the call was given: a different handle each call
        ln = n.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        where = ast.unparse(arg)[:60]
        out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                    "symbol": ".".join(reversed(names[:2])), "scenario": "client_per_call", "call": name, "text": f"client_per_call:{name}:{code}",
                    "code": code, "in_async": isinstance(fn, ast.AsyncFunctionDef), "function": fn.name, "in_function": True,
                    "lib": top, "replay": False, "kwargs": {}, "dynamic": [], "loop": "",
                    "aside": _py_client_aside(n, fn, parents, chain, al),
                    "unlisted": {"opened_on": where,
                                 "words": f"{name}({where}) is built on every call of {fn.name}, on the same place each time: one instance "
                                          "kept after the first call would serve every call. Not measured: no stand-in for this library."}})
    return out


__all__ = ["py_unlisted_sites"]
