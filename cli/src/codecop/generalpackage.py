"""Targeted regression cases against a real package, in the existing offline Exec container.

Only the functions execution level can import repository modules. Keep the source tree separate
from the trusted harness. Never accept a shell command, archive, source list or install list from
the agent. A suggested repair is an optional second copy of the same inputs.
"""
from __future__ import annotations

import ast
import hashlib
import os
import re
from pathlib import Path

from . import exec as X
from . import package_target, proofenv, pymetadata
from .observation import same
from . import compiled, workspaces, generalgo, generalnode, godeps, nodedeps, pythondeps, wheelset
from .families.isolate import ENV_FILE

_DEPENDENCIES = {"python": wheelset, "go": godeps, "node": nodedeps,
                 **{lang: compiled.adapter(lang) for lang in compiled.IMAGES}}

_MARKERS = {"python": ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "requirements.in", "Pipfile", "Pipfile.lock",
                         "poetry.lock", "uv.lock", "pylock.toml", "pdm.lock"),
            "go": ("go.mod",), "node": ("package.json",)}
_SUFFIXES = {"java": (".java",), "rust": (".rs",), "python": (".py",), "node": (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"), "go": (".go",)}
_SKIP = {"node_modules", "dist", "build", "coverage", "__pycache__", "venv", "env", "envs", "target", "tests", "test", "examples"}
_PRIVATE = re.compile(r"(^|[._-])(secrets?|credentials?|private[-_]?keys?|keys|tokens?|passwords?)([._-]|$)", re.I)


def _safe(name: str) -> bool:
    return not (name.startswith(".") or "\\" in name or ENV_FILE.search(name.lower()) or _PRIVATE.search(name))


def _regular(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _target(ld: dict) -> str:
    return str(ld.get("function_at") or ld.get("act_at") or "").rpartition(":")[0]


def _base(root: Path, ld: dict) -> Path | None:
    target = _target(ld)
    lang = generalnode.lang_of(target)
    rel = Path(target)
    if "\x00" in target or not lang or not target.endswith(_SUFFIXES[lang]) or rel.is_absolute() or rel.as_posix() != target:
        return None
    path = root
    for part in rel.parts:
        path /= part
        if not _safe(part) or part in _SKIP or path.is_symlink():
            return None
    if not path.is_file():
        return None
    if lang in compiled.IMAGES:
        try:
            return _DEPENDENCIES[lang].base(root, path)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            return None
    d = path.parent
    while True:
        if any(_regular(d / name) for name in _MARKERS[lang]):
            return workspaces.base(root, d, lang)
        if d == root:
            return None if lang == "go" else root
        d = d.parent


def eligible(ex, root: Path, ld: dict) -> bool:
    return X.allows(ex.level, "function") and _base(Path(root), ld) is not None


def prompt(root: Path, ld: dict) -> str:
    target = _target(ld)
    base = _base(Path(root), ld)
    if not base:
        return ""
    lang = generalnode.lang_of(target)
    rel = (Path(root) / target).relative_to(base)
    how = _DEPENDENCIES[lang].prompt(base, rel.as_posix()) if lang in compiled.IMAGES else {
        "python": "Python: import the real module normally (package root and src on sys.path). "
                  "Define def scenario(case). Declared dependencies are installed as wheels.",
        "node": f"Node 24: import from '/work/in/repo/{rel}' or a public entry that loads it. Use exact extensions. "
                "Define export function scenario(c) (can be async). Use local and declared npm dependencies. No JSX. "
                "Date.now(), new Date() and performance.now() are frozen. Never poll them or busy-wait. "
                "Use explicit events, controlled promise resolution and bounded waits. If the contract needs "
                "a moving clock that the package cannot supply, return cannot_build.",
        "go": "Go: provide a package main client importing the real package by its go.mod path and encoding/json. "
              "If the target itself is package main, call its functions directly without importing it. "
              "The harness compiles the driver as a same-package test, including single-file go:generate go run tools. "
              "Define func scenario(c json.RawMessage) any. Use local, vendored or declared Go modules. No cgo.",
    }[lang]
    return f"""## Real package test
Use route "package" and file "{target}". The sandbox copies actual source under {base.relative_to(root)} as
/work/in/repo with its package structure. {how} No network. Use a focused regression test of the real API,
following the repository's tests. Use the public entry point where possible and include production validation.
Do not lift, rewrite or mock anything. Leave stand_ins, stubbed, prelude, names and more empty. No shell commands.
Return driver, cases, notes and likelihood. Exercise the cited function inside scenario for every trigger and control, including repeats.
Calling it once during import is insufficient. Return only a short
JSON-compatible observation, never a pass/fail judgment. Each case runs twice and must be deterministic.
Provide cases as {{case: JSON text, expected: JSON text, control: bool, intent: "path:line", why: string}}.
Include at least one trigger with expected and a repository citation for that expectation ("none" if unknown)
and a different nearby control with control true. Give the control's expected output too when known.
Use pinned_by_test for an existing test that expects the current behavior. Explain the path exercised in notes.
The priority is to demonstrate the failure. A repair is optional. Only if straightforward, provide fix
[{{file, old, new}}] as exact unique source replacements and summarize it in fix_words."""


def _sources(base: Path, lang: str, limit: int) -> dict[str, str]:
    """Read just source, preserving relative imports. Do not truncate a module to fit a run."""
    if lang in compiled.IMAGES:
        return _DEPENDENCIES[lang].sources(base, limit)
    workspace = workspaces.sources(base, lang, limit)
    if workspace is not None:
        return workspace
    files = {}
    metadata = {"python": (), "node": ("package.json",), "go": ("go.mod", "go.sum", "vendor/modules.txt")}[lang]
    for d, dirs, names in os.walk(base):
        dirs[:] = sorted(n for n in dirs if _safe(n) and n not in _SKIP and not (Path(d) / n).is_symlink())
        for name in sorted(names):
            p = Path(d) / name
            rel = p.relative_to(base).as_posix()
            if not _safe(name) or not (name.endswith(_SUFFIXES[lang]) or rel in metadata) or not _regular(p):
                continue
            if name.endswith(("_test.go", ".d.ts", ".test.ts", ".test.js", ".spec.ts", ".spec.js")):
                continue
            limit -= p.stat().st_size
            if limit < 0 or len(files) >= 4000:
                raise ValueError("package exceeds the exec input limit")
            files[rel] = p.read_bytes().decode("utf-8")
    return files


def _excluded_sibling(target: Path, source: str) -> bool:
    """Check explicit sibling imports without opening excluded modules or reporting their names."""
    try:
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.ImportFrom) or node.level != 1:
                continue
            names = [node.module] if node.module else [alias.name for alias in node.names]
            for name in names:
                if name.isidentifier() and not _safe(name + ".py") and _regular(target.with_name(name + ".py")):
                    return True
    except (OSError, SyntaxError, ValueError, RecursionError):
        pass
    return False


def _requirements(base: Path) -> list[str]:
    from packaging.requirements import Requirement
    return sorted({Requirement(s).name for s in pythondeps.resolve(base) if not s.startswith("-c ")})


def _driver(lang: str, driver: str, rel: str, files: dict) -> str:
    """Require the real entry point and reject a driver that supplies its own implementation."""
    if lang == "python":
        from .generalprove import _touches
        tree = ast.parse(driver)
        if not any(isinstance(n, ast.FunctionDef) and n.name == "scenario" for n in tree.body):
            raise ValueError("define scenario(case)")
        imports = {a.asname or a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        if _touches(driver, imports) or "sys.modules" in driver or "unittest.mock" in driver:
            raise ValueError("do not replace a package import")
        return driver
    if lang == "node":
        if not generalnode.EXPORTS_SCENARIO.search(driver) or "/work/in/repo/" not in driver:
            raise ValueError(f"export scenario and import the package containing /work/in/repo/{rel}")
        return driver
    if lang in compiled.IMAGES:
        return _DEPENDENCIES[lang].driver(driver, rel, files)
    # The sandbox imports the target for instrumentation. Allow callers through a higher-level API.
    package_target.go_import(rel, files)
    if "scenario" not in generalgo.defined(driver):
        raise ValueError("import the real Go module and define func scenario")
    if re.search(r"(?m)^-- .* --$", driver):
        raise ValueError("provide a single Go driver without archive headers")
    return generalgo.archive({generalgo.DRIVER: generalgo._main(driver)})


def _repaired(files: dict, prefix: Path, ans: dict, lang: str) -> dict:
    updated = files.copy()
    for change in ans.get("fix") or []:
        f = str(change.get("file") or ans["file"])
        name = Path(f).relative_to(prefix).as_posix()
        old = change.get("old")
        if not old or name not in files or not name.endswith(_SUFFIXES[lang]) or updated[name].count(old) != 1:
            raise ValueError("repair must replace unique source text in the package")
        updated[name] = updated[name].replace(old, change["new"])
    if updated == files:
        raise ValueError("repair does not change the package")
    return updated


def _digest(files: dict) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + hashlib.sha256(files[name].encode()).digest())
    return h.hexdigest()


def source_identity(root: Path, ld: dict) -> str:
    """A new file, new package boundary or changed image can change an import's behavior."""
    root = Path(root)
    lang = generalnode.lang_of(_target(ld))
    base = _base(root, ld)
    if not base:
        return "unavailable"
    st = X.policy(root)["settings"]
    try:
        sources = _sources(base, lang, min(10, int(st["max_input_mb"])) << 20)
        if lang == "python":
            sources.update(pymetadata.generated(base, sources))
        image_key = lang + "_image" if lang in compiled.IMAGES else X.LANGS[lang]["image"]
        meta = {"image": st[image_key], "base": str(base.relative_to(root)), "source": _digest(sources)}
        meta["dependencies"] = _DEPENDENCIES[lang].identity(base)
        meta["install"] = str(st["install"])
        meta["evidence"] = "per-call-1"
        if lang in ("python", "node"):
            registry = st["index_url" if lang == "python" else "npm_registry"]
            meta["registry"] = hashlib.sha256(registry.encode()).hexdigest()
        return _digest(meta)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return "unavailable"


def run(ex, root: Path, ld: dict, ans: dict, st: dict, log=None) -> tuple[dict, list[str], dict]:
    """Build the test and measure it. Only metadata and bounded observations leave this module."""
    from .generalprove import _json, measure
    root, target = Path(root), _target(ld)
    if not eligible(ex, root, ld) or ans.get("file") != target:
        return {}, ["package execution requires functions level and the original lead file"], {}
    if any(ans.get(k) for k in ("stand_ins", "stubbed", "prelude", "more")):
        return {}, ["a package test cannot have stand-ins, a prelude or lifted declarations"], {}
    cases = ans.get("cases") or []
    if not isinstance(cases, list) or any(not isinstance(c, dict) for c in cases):
        return {}, ["cases must be a list of regression inputs"], {}
    if not 2 <= len(cases) <= int(st["general_max_cases"]) or not any(c.get("control") for c in cases) or all(c.get("control") for c in cases):
        return {}, ["provide trigger and control cases within general_max_cases"], {}
    for c in cases:
        expected = c.get("expected") not in (None, "")
        if "case" not in c or not _json(c["case"])[0] or (expected and not _json(c["expected"])[0]) or (not c.get("control") and not expected):
            return {}, ["every case needs a JSON input and every trigger a JSON expectation"], {}
    if any(same(_json(t["case"])[1], _json(c["case"])[1]) for t in cases if not t.get("control") for c in cases if c.get("control")):
        return {}, ["control inputs must be different from trigger inputs"], {}
    base = _base(root, ld)
    if base is None:
        return {}, ["package source changed before the run"], {}
    lang = generalnode.lang_of(target)
    prefix = base.relative_to(root)
    rel = Path(target).relative_to(prefix).as_posix()
    try:
        files = _sources(base, lang, min(10, int(ex.st["max_input_mb"])) << 20)
        if rel not in files:
            return {}, ["target not present in package source"], {}
        driver = _driver(lang, str(ans.get("driver") or ""), rel, files)
        imports = _requirements(base) if lang == "python" else []
        manifests = pythondeps.manifests(base) if lang == "python" else []
    except (OSError, SyntaxError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as e:
        return {}, [f"package unavailable: {str(e)[:200]}"], {}
    generated = pymetadata.generated(base, files) if lang == "python" else {}
    package = {"before": {**files, **generated}}
    meta = {"lang": lang, "lines": sum(t.count("\n") + 1 for t in files.values()), "imports": imports,
            "files": sorted((prefix / f).as_posix() for f in files if f != "codecop-members.json"), "sha_old": _digest(package["before"])}
    meta["files"] += [(prefix / n).as_posix() for n in manifests]
    if generated:
        meta["generated_metadata"] = [(prefix / n).as_posix() for n in generated]
        if log:
            log("Prepared version metadata from the package's declared release settings")
    if ans.get("fix"):
        try:
            package["after"] = {**_repaired(files, prefix, ans, lang), **generated}
            meta["sha_new"] = _digest(package["after"])
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            meta["repair_problem"] = str(e)[:200]
    built = {**meta, "base": prefix.as_posix(), "log": log, "target": rel, "old": driver, "new": driver if "after" in package else None, "package": package}
    location = str(ld.get("function_at") or ld.get("act_at") or "")
    markers = package_target.markers(lang, location, {tag: fs[rel] for tag, fs in package.items()})
    built["markers"] = markers
    result = measure(ex, built, cases, f"{target}:package:{ld['id']}")
    if (lang == "python" and result.get("code") in ("import_failed", "dependency_missing")
            and _excluded_sibling(base / rel, files[rel])):
        result["package_note"] = "The target references a local module excluded by the private file filter."
    if lang == "go" and result.get("code") == "import_failed" and result.get("exc") == "GoTargetExcluded":
        result["code"] = "go_target_excluded"
    if lang == "go" and result.get("code") == "import_failed" and result.get("exc") == "BuildError":
        # An excluded source file can define the missing identifier. Never open it
        # or include its name in a repair prompt.
        missing = {s.lower() for s in re.findall(r"undefined: (\w+)", result.get("detail") or "")}
        if missing and any(p.stem.lower() in missing and not _safe(p.name) and _regular(p)
                           for p in (base / rel).parent.glob("*.go")):
            result["package_note"] = "A missing Go symbol matches a source file excluded by the private file filter."
            result.pop("detail", None)
    if result.get("code") == "target_not_reached":
        result["detail"] = f"Call the real function at {location} inside scenario for every trigger and control."
    if markers and result.get("ok"):
        result["target_execution"] = {"at": location, "scope": "function" if markers["before"] else "file",
                                      "cases": len(cases), "repeats": 2}
    return meta, [], result


def _go_generator(target: str, files: dict[str, str]) -> bool:
    """Only allow an ignored tool as a standalone file when the repo runs it that way."""
    src = files.get(target, "")
    if not re.search(r"(?m)^//go:build[ \t]+(?:ignore|generate)[ \t]*$", src) or not re.search(r"(?m)^package\s+main\b", src):
        return False
    for path, text in files.items():
        if path.endswith(".go") and "//go:generate" in text:
            for name, rest in re.findall(r"(?m)^//go:generate[ \t]+go[ \t]+run[ \t]+([\w./-]+\.go)\b(.*)$", text):
                # go run takes a sequence of .go inputs until its first program
                # argument. Later arguments may be output filenames ending in .go.
                if rest and not rest[0].isspace():
                    continue
                args = rest.split()
                if args and (args[0].endswith(".go") or not re.fullmatch(r"[\w./=-]+", args[0])):
                    continue
                if os.path.normpath(Path(path).parent / name) == target:
                    return True
    return False


def execute(ex, built: dict, tag: str, plan: dict, ref: str) -> dict:
    from .generalprove import SENTINEL
    lang = built["lang"]
    files = {"repo/" + n: t for n, t in built["package"][tag].items()}
    snippet = built["old"]
    if lang in compiled.IMAGES:
        files.update(_DEPENDENCIES[lang].files(built["target"], built["package"][tag]))
    elif lang != "go":
        node = lang == "node"
        files[generalnode.SNIPPET_OLD if node else "codecop_snippet_old.py"] = snippet
        snippet = generalnode.SENTINEL if node else SENTINEL

    if tag in built.get("markers", {}):
        plan = {**plan, "target_marker": built["markers"][tag]}
        if lang == "go":
            plan["generator"] = _go_generator(built["target"], built["package"][tag])
            plan["target_import"] = package_target.go_import(built["target"], built["package"]["before"])

    def attempt():
        return ex.run(op="diff_pair", plan={**plan, "package": True, "target": built["target"]}, snippet=snippet,
                      imports=built["imports"], proof_level="function", purpose="exec", ref=f"{ref}:{tag}", finding=ref,
                      lang=lang, extra_files=files, package_base=built["base"], dev=built.get("dev", False), log=built["log"])

    return proofenv.baseline(ex, built, attempt) if tag == "before" else attempt()
