"""Read package declarations as data. Only validated index requirements reach the wheel installer."""
from __future__ import annotations

import ast
import configparser
import json
import re
import tomllib
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from . import workspaces

_DEV = ("dev", "development", "tests", "test", "testing")
_LOCKS = ("uv.lock", "poetry.lock", "pylock.toml", "pdm.lock")
_METADATA = ("pyproject.toml", "setup.cfg", "setup.py", "Pipfile", "Pipfile.lock", *_LOCKS)
_INCLUDE = re.compile(r"(-r|--requirement|-c|--constraint)[ =]*([\w./-]+\.(?:txt|in|pip|lock))$")
_SELF = re.compile(r"(?:(?:-e|--editable)\s+)?\.(?:\[([\w., -]+)\])?")
_LOCAL = {"path", "file", "url", "git", "hg", "svn", "bzr", "workspace", "editable", "virtual"}


def _read(base: Path, name: str) -> str:
    path = base
    for part in Path(name).parts:
        if not re.fullmatch(r"[\w][\w.-]*", part) or re.search(
            r"(?:^|[._-])(?:env|keys?|secrets?|credentials?|tokens?|passwords?)(?:[._-]|$)", part, re.I
        ):
            return ""
        path /= part
        if path.is_symlink():
            return ""
    if not path.is_file():
        return ""
    if path.stat().st_size > 16 << 20:
        raise ValueError("Python dependency manifest exceeds 16 MiB")
    return path.read_text(encoding="utf-8-sig")


def _requirements(base, dev, files, extras=None, project=False):
    """Only follow in-tree, plain requirements files. Never copy options or index settings."""
    groups = ("base", "prod", "production", "main", "runtime", "common", *(_DEV if dev else ()))
    pending = [("requirements.txt", False), ("requirements.in", False), ("constraints.txt", True)]
    pending.extend((f"requirements{sep}{group}.{ext}", False)
                   for group in groups for sep in ("-", "/", "_", ".") for ext in ("txt", "in"))
    if dev:
        pending.extend((f"{group}-requirements.{ext}", False) for group in _DEV for ext in ("txt", "in"))
    seen = set()
    while pending:
        name, constraint = pending.pop()
        if (name, constraint) in seen:
            continue
        if len(seen) >= 512:
            raise ValueError("too many Python requirement files")
        seen.add((name, constraint))
        data = _read(base, name)
        if not data:
            continue
        files.add(name)
        if len(files) > 64 or len(data) > 2 << 20:
            raise ValueError("Python requirements exceed package limits")
        lines = data.replace("\\\n", " ").splitlines()
        if not dev and project and any(_SELF.fullmatch(s.strip()) for s in lines):
            continue  # requirements for testing the local project
        for line in lines:
            line = re.split(r"\s(?:#|--hash=)", line.strip(), maxsplit=1)[0].strip()
            if len(line) > 2048:
                continue
            if m := _INCLUDE.fullmatch(line):
                child = Path(name).parent / m[2]
                if ".." not in child.parts and not child.is_absolute():
                    pending.append((child.as_posix(), constraint or m[1] in ("-c", "--constraint")))
            elif m := _SELF.fullmatch(line):
                if extras is not None and m[1]:
                    extras.update(s.strip() for s in m[1].split(","))
            elif line and not line.startswith(("-", "#")):
                yield line, constraint


def manifests(base: Path) -> list[str]:
    """Relative input paths for cache invalidation, including nested requirements files."""
    files = set()
    for rel in [Path("."), *workspaces.members(base, "python")]:
        folder = base / rel
        names = {s for s in _METADATA if not (folder / s).is_symlink() and (folder / s).is_file()}
        for _ in _requirements(folder, True, names):
            pass
        files.update((rel / name).as_posix() for name in names)
    if sum((base / s).stat().st_size for s in files) > 32 << 20:
        raise ValueError("Python dependency manifests exceed 32 MiB")
    return sorted(files)


def _version(spec: str) -> str:
    if spec == "*":
        return ""
    # Poetry's caret and tilde use different upper bounds for zero-major versions.
    if m := re.fullmatch(r"([~^])(\d+(?:\.\d+)*)", spec):
        nums = [int(n) for n in m[2].split(".")]
        i = min(1, len(nums) - 1) if m[1] == "~" else next((i for i, n in enumerate(nums) if n), len(nums) - 1)
        return ">=" + m[2] + ",<" + ".".join(map(str, [*nums[:i], nums[i] + 1]))
    return ("==" if spec[:1].isdigit() else "") + spec


def _table(deps: dict, dev: bool):
    """Translate the registry subset of Poetry and Pipenv's dependency tables."""
    for name, val in deps.items():
        if name == "python":
            continue
        for item in val if isinstance(val, list) else [val]:
            info = {"version": item} if isinstance(item, str) else item
            if not isinstance(info, dict) or _LOCAL.intersection(info) or (info.get("optional") and not dev):
                continue
            extra = "[" + ",".join(info["extras"]) + "]" if info.get("extras") else ""
            markers = [info["markers"]] if info.get("markers") else []
            if py := info.get("python"):
                for part in _version(py).split(","):
                    if part:
                        m = re.fullmatch(r"([><=!~]+)\s*([\d.*]+)", part.strip())
                        if not m:
                            break
                        markers.append(f'python_full_version {m[1]} "{m[2]}"')
                else:
                    py = None
                if py:
                    continue
            if platform := info.get("platform"):
                markers.append(f'sys_platform == "{platform}"')
            suffix = " ; " + " and ".join(f"({s})" for s in markers) if markers else ""
            yield name + extra + _version(info.get("version", "*")) + suffix


def _legacy(base, dev):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(_read(base, "setup.cfg"))
    yield from cfg.get("options", "install_requires", fallback="").splitlines()
    if dev:
        for group in _DEV:
            yield from cfg.get("options.extras_require", group, fallback="").splitlines()
    # No execution of setup.py or its imports. Only constant lists in a setup call.
    text = _read(base, "setup.py")
    if len(text) > 256_000:
        return
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "setup":
            for k in node.keywords:
                if k.arg == "install_requires" and isinstance(k.value, (ast.List, ast.Tuple)):
                    yield from (v.value for v in k.value.elts if isinstance(v, ast.Constant))


def _declarations(base, doc, dev, extras):
    project = doc.get("project", {})
    tool = doc.get("tool", {})
    poetry = tool.get("poetry", {})
    if not isinstance(project.get("dependencies", []), list):
        raise ValueError("expected a dependencies array")
    yield from project.get("dependencies", [])
    yield from _table(poetry.get("dependencies", {}), dev)
    if dev:
        groups = doc.get("dependency-groups", {})
        pending = list(_DEV)
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            for entry in groups.get(name, []):
                if isinstance(entry, dict) and "include-group" in entry:
                    pending.append(entry["include-group"])
                else:
                    yield entry
        for name in set(_DEV) | extras:
            yield from project.get("optional-dependencies", {}).get(name, [])
        for name in _DEV:
            yield from _table(poetry.get("group", {}).get(name, {}).get("dependencies", {}), dev)
        yield from _table(poetry.get("dev-dependencies", {}), dev)
        yield from tool.get("uv", {}).get("dev-dependencies", [])
    if not project.get("dependencies") and not poetry.get("dependencies"):
        yield from _legacy(base, dev)
    if data := _read(base, "Pipfile.lock"):
        lock = json.loads(data)
        yield from _table(lock.get("default", {}), dev)
        if dev:
            yield from _table(lock.get("develop", {}), dev)
    elif data := _read(base, "Pipfile"):
        pf = tomllib.loads(data)
        yield from _table(pf.get("packages", {}), dev)
        if dev:
            yield from _table(pf.get("dev-packages", {}), dev)


def _pins(base, excluded):
    """Constrain the resolver, without turning unrelated or platform-specific wheels into roots."""
    versions = {}
    for name in _LOCKS:
        if data := _read(base, name):
            lock = tomllib.loads(data)
            for pkg in lock.get("package", lock.get("packages", [])):
                key = canonicalize_name(pkg["name"])
                src = pkg.get("source", {})
                if (_LOCAL.intersection(pkg) or (_LOCAL - {"url"}).intersection(src)
                        or src.get("type") in ("directory", "git", "file", "url")):
                    excluded.add(key)
                elif ver := pkg.get("version"):
                    markers = pkg.get("resolution-markers", [])  # uv split versions
                    selector = " or ".join(f"({m})" for m in markers) or pkg.get("marker") or pkg.get("markers")
                    versions.setdefault(key, {})[ver] = selector
            break
    for key, choices in versions.items():
        if len(choices) == 1:
            yield f"{key}=={next(iter(choices))}"
        elif all(isinstance(m, str) and m for m in choices.values()):
            for version, marker in choices.items():
                yield f"{key}=={version}; {marker}"


def _requirement(line, constraint, excluded):
    if not isinstance(line, str) or len(line) > 2048 or re.search(r"[\r\n@#$/\\:]|\s--", line):
        return None
    try:
        req = Requirement(line)
    except InvalidRequirement:
        return None
    if (req.url or canonicalize_name(req.name) in excluded or (constraint and req.extras)
            or req.name.lower().endswith((".whl", ".zip", ".tar", ".tar.gz", ".tgz"))):
        return None
    return ("-c " if constraint else "") + str(req)


def resolve(base: Path, *, dev: bool = True) -> list[str]:
    """Index requirements and '-c ' constraints for one isolated pip resolution."""
    try:
        excluded, entries = set(), []
        for rel in [Path("."), *workspaces.members(base, "python")]:
            folder = base / rel
            doc = tomllib.loads(_read(folder, "pyproject.toml"))
            sources = doc.get("tool", {}).get("uv", {}).get("sources", {})
            excluded.update(canonicalize_name(k) for k, v in sources.items()
                            if any(_LOCAL.intersection(s) for s in (v if isinstance(v, list) else [v])))
            for info in (doc.get("project", {}), doc.get("tool", {}).get("poetry", {})):
                if info.get("name"):
                    excluded.add(canonicalize_name(info["name"]))
            entries.extend((s, True) for s in _pins(folder, excluded))
            extras = set()
            entries.extend(_requirements(folder, dev, set(), extras, bool(doc.get("project", {}).get("dependencies"))))
            entries.extend((s, False) for s in _declarations(folder, doc, dev, extras))
        specs = {r for line, constraint in entries if (r := _requirement(line, constraint, excluded))}
        if sum(map(len, specs)) > 900_000 or len(specs) > 10_000:
            raise ValueError("too many Python dependency declarations")
        return sorted(specs) if any(not s.startswith("-c ") for s in specs) else []
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, configparser.Error):
        # Malformed declarations may contain registry credentials. Never report their text.
        raise ValueError("could not read Python dependencies, check manifests and lockfiles") from None


def wheel_fallback(base: Path, specs: list[str]) -> list[str]:
    """Omit only dev roots pinned exclusively to source archives by uv.

    Keep every constraint so a transitive dependency cannot silently float.
    A package with any wheel (including a different platform) is ambiguous.
    """
    data = _read(base, "uv.lock")
    if not data:
        return specs
    source_only = {}
    for pkg in tomllib.loads(data).get("package", []):
        key = canonicalize_name(pkg["name"])
        only = bool(pkg.get("sdist")) and not pkg.get("wheels")
        source_only[key] = source_only.get(key, True) and only
    blocked = {k for k, v in source_only.items() if v}
    if not blocked:
        return specs
    runtime = resolve(base, dev=False)
    blocked.difference_update(canonicalize_name(Requirement(s).name)
                              for s in runtime if not s.startswith("-c "))
    return [s for s in specs if s.startswith("-c ") or canonicalize_name(Requirement(s).name) not in blocked]
