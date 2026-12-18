"""Local setup hints. Persist only validated paths, tool names and fingerprints."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import posixpath
import re
from uuid import uuid4

from . import exec as isolated
from .archmap.knowledge import shared_dir
from .generalpackage import _safe
from .proofs.change import ChangeError, git

_GAPS = ("collection_failed", "setup_failed", "dependency_missing", "target_not_reached", "test_incomplete", "missing_git", "missing_tool")
_BLOCKED = re.compile(r"(^|[./_-])(env|private|passwd|auth|credentials?|secrets?|tokens?|passwords?|keys?|"
                      r"conftest|pytest|pyproject|settings|config|tox|npmrc)([./_-]|$)", re.I)
_SENSITIVE = re.compile(r"""(?ix)-----BEGIN\s|://[^/\s:@]+:[^/\s@]+@|\b(?:AKIA[A-Z0-9]{16}|sk-[\w-]{16,}|gh[pousr]_[\w]{20,})|
                         (?:password|passwd|pwd|secret|token|(?:api|private|access)[_-]?key|authorization)["']?\s*[:=]""")
_MEMBERS = "repo/codecop-members.json"


_TOOL = re.compile(r"[a-z][a-z0-9-]{0,39}")
_CALL = {
    "node": r"(?:[\w$]+\.)?(?:execFile|spawn)(?:Sync)?",
    "go": r"exec\.Command",
    "rust": r"(?:std::process::)?Command::new",
    "java": r"(?:java\.lang\.)?ProcessBuilder",
    "python": r"subprocess\.(?:run|Popen|call|check_call|check_output)",
}


def literal_tools(source, lang):
    """Use the existing parsers. Ignore comments, shell text and computed program names."""
    from .archmap import slice as syntax
    if lang not in _CALL:
        return set()
    tree = syntax.parser("tsx" if lang == "node" else lang).parse(source.encode())
    names = set()
    for node in syntax._walk(tree.root_node):
        if node.type not in ("call", "call_expression", "object_creation_expression") or node.has_error:
            continue
        callee = node.child_by_field_name("type" if lang == "java" else "function")
        args = node.child_by_field_name("arguments")
        if not (callee and args and args.named_children and re.fullmatch(_CALL[lang], callee.text.decode())):
            continue
        first = args.named_children[0]
        if lang == "python":
            if any(arg.type in ("keyword_argument", "dictionary_splat") and
                   (arg.type == "dictionary_splat" or arg.child_by_field_name("name").text in (b"shell", b"executable"))
                   for arg in args.named_children):
                continue
            if first.type in ("list", "tuple") and first.named_children:
                first = first.named_children[0]
        match = re.fullmatch(r"""(["'])([a-z][a-z0-9-]{0,39})\1""", first.text.decode())
        if match and not match[2].endswith("-") and not _BLOCKED.search(match[2]):
            names.add(match[2])
    return names


def _validate_tools(root, check, tools):
    if (not isinstance(tools, list) or len(tools) > 4 or
            any(not isinstance(n, str) or not _TOOL.fullmatch(n) or n.endswith("-") for n in tools)):
        raise ValueError("Invalid sandbox tool selection.")
    if check and tools:
        from .reviewchecks import _source
        path = check["path"]
        if not _source(root, path) or (root / path).stat().st_size > 1 << 20:
            raise ValueError("Tool evidence unavailable.")
        source = (root / path).read_text(errors="replace")
        if not set(tools) <= literal_tools(source, check.get("lang", "python")):
            raise ValueError("Choose only literal tools invoked by this test source.")
    return sorted(set(tools))


def eligible(check):
    return bool(check.get("state") == "untested" and check.get("selector") and check.get("code") in _GAPS)


def _paths(values, limit):
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError("Invalid setup path list.")
    for name in values:
        if (not isinstance(name, str) or len(name) > 400 or not re.fullmatch(r"[\w-][\w./-]*", name)
                or name != Path(name).as_posix() or _BLOCKED.search(name)
                or not all(_safe(part) for part in Path(name).parts)):
            raise ValueError("Use safe repository-relative setup paths.")
    return list(dict.fromkeys(values))


def _tracked(root, names):
    if not names:
        return set()
    try:
        entries = git(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", *names)
    except ChangeError:
        raise ValueError("Cannot verify setup paths.") from None
    return {row.partition("\t")[2] for row in entries.split("\0")
            if row.startswith(("100644 ", "100755 ")) and row.partition("\t")[0].endswith(" 0")}


def data_name(path):
    """Cheap candidate filter. Runtime still checks Git, content and size."""
    try:
        _paths([path], 1)
    except ValueError:
        return False
    return (Path(path).suffix.lower() in (".csv", ".json", ".toml", ".txt", ".yaml", ".yml")
            and Path(path).name.lower() not in ("codecop.toml", "codecop-members.json", "package.json", "cargo.toml",
                                               "tsconfig.json", "jsconfig.json", "package-lock.json", "pnpm-lock.yaml"))


class FixtureLimit(ValueError):
    """Explain a resource limit separately from missing inputs or a test failure."""


def data_files(root, names, *, capacity=None):
    """Resolve bounded, tracked fixture bytes without following linked paths."""
    names = _paths(names, 32)
    tracked = _tracked(root, names)
    data, remaining = {}, (4 << 20) if capacity is None else capacity
    for name in names:
        path = root / name
        try:
            if (name not in tracked or not data_name(name)
                    or path.resolve() != path or not path.is_file() or path.stat().st_mode & 0o111):
                raise ValueError("Use tracked text fixtures only.")
            limit = min(remaining, 1 << 20) if capacity is None else remaining
            with path.open("rb") as f:
                value = f.read(limit + 1)
            if len(value) > limit:
                raise FixtureLimit("Tracked fixtures exceed the sandbox input limit.")
            if b"\x00" in value or _SENSITIVE.search(value.decode("utf8")):
                raise ValueError("Unsafe setup fixture.")
            remaining -= len(value)
            data[name] = value
        except (OSError, RuntimeError, UnicodeError):
            raise ValueError("Cannot read setup fixture safely.") from None
    return data


def _validate(root, plan, check=None, *, capacity=None):
    if not isinstance(plan, dict) or plan.keys() - {"files", "import_roots", "tools"}:
        raise ValueError("Use fixture paths, Python import roots or source-backed tools.")
    tools = _validate_tools(root, check, plan.get("tools", []))
    roots = _paths(plan.get("import_roots", []), 8)
    data = data_files(root, plan.get("files", []), capacity=capacity)
    if check and check.get("lang"):
        if roots or any(not Path(name).is_relative_to(check["base"]) for name in data):
            raise ValueError("Use only fixtures inside the selected package. Import roots are Python-only.")
    if not roots and not data and not tools:
        raise ValueError("Provide a fixture, import root or required tool.")
    tracked = _tracked(root, roots)
    for name in roots:
        folder = root / name
        if (not folder.is_dir() or folder.resolve() != folder
                or not any(p.startswith(name + "/") and p.endswith(".py") for p in tracked)):
            raise ValueError("Import roots must contain tracked Python sources.")
    return {"files": list(data), "import_roots": roots, **({"tools": tools} if tools else {})}, data, tracked


def validate(root, plan, check=None):
    return _validate(root, plan, check)[0]


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _apply(ex, base, check, files, plan):
    from .generalpackage import _DEPENDENCIES
    try:
        plan, data, tracked = _validate(ex.root, plan, check)
    except FixtureLimit:
        # Only literal, source-discovered resources may use the package input
        # allowance. Agent-selected paths retain the smaller per-file limit.
        discovered = _discover(ex, base, check, files, "") or {}
        if not set(plan["files"]) <= set(discovered.get("files", [])):
            raise
        remaining = (int(ex.st["max_input_mb"]) << 20) - sum(map(len, files.values()))
        plan, data, tracked = _validate(ex.root, plan, check, capacity=max(0, remaining))
    lang = check.get("lang", "python")
    # Python stages repository paths. Native runners preserve the package layout.
    prefix = base.relative_to(ex.root) if check.get("lang") else Path(".")
    fixtures = {"repo/" + Path(k).relative_to(prefix).as_posix(): v for k, v in data.items()}
    if fixtures.keys() & files.keys():
        raise ValueError("A fixture cannot replace a staged input.")
    members = json.loads(files.get(_MEMBERS, "[]"))
    updated = {**files, **fixtures}
    sources = set()
    for name in plan["import_roots"]:
        paths = {k for k in files if k.startswith("repo/" + name + "/") and k.endswith(".py")}
        if not (ex.root / name).is_relative_to(base) or not paths or any(k[5:] not in tracked for k in paths):
            raise ValueError("Use only tracked import roots in the staged Python package.")
        sources.update(paths)
    if plan["import_roots"]:
        updated[_MEMBERS] = json.dumps(list(dict.fromkeys(plan["import_roots"] + members)))
    if sum(len(v) for v in updated.values()) > int(ex.st["max_input_mb"]) << 20:
        raise FixtureLimit("Setup exceeds the execution input limit.")
    # The countercheck substitutes one implementation file only. Validate its
    # environment against the same unmodified staged inputs as the head run.
    original = getattr(ex, "_review_files", {}).get(base, files) if check.get("_substitute") else files
    sources.add("repo/" + Path(check["path"]).relative_to(prefix).as_posix())
    hashes = {k: hashlib.sha256(original[k]).hexdigest() for k in sources}
    hashes.update({k: hashlib.sha256(v).hexdigest() for k, v in data.items()})
    settings = getattr(ex, "pol", {}).get("settings", ex.st)
    registry = settings.get("npm_registry") if lang == "node" else settings.get("index_url")
    signature = _hash([plan, hashes, members, _DEPENDENCIES[lang].identity(base), registry])
    return updated, {"plan": plan, "fingerprint": signature}


def _path(ex, base, check):
    image = (getattr(ex, "_native_images", {}).get(check["lang"]) if check.get("lang")
             else getattr(ex, "_review_image_id", None))
    if image:
        identity = [base.relative_to(ex.root).as_posix(), check["path"], check["runner"], check["selector"],
                    image, ex.st.get("runtime")]
        try:
            return shared_dir(ex.root) / "test-profiles" / (_hash(identity) + ".json")
        except (OSError, ChangeError, TypeError, ValueError):
            pass
    return None


def _clean(root):
    try:
        return not git(root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
    except ChangeError:
        return False


def _discover(ex, base, check, files, reason):
    """Try only literal resource paths referenced by this selection, never whole data directories."""
    prefix = base.relative_to(ex.root) if check.get("lang") else Path(".")
    test = Path(check["path"]).relative_to(prefix)
    names = [test]
    if check.get("lang") == "go":
        names = [p for k in files if k.endswith("_test.go") and (p := Path(k).relative_to("repo")).parent == test.parent]
    folders = {test.parent, Path(".")}
    if check.get("lang") == "rust":
        folders.add(Path(check["manifest"]).parent)
    tools = []
    if reason in ("missing_tool", "missing_git"):
        source = files["repo/" + test.as_posix()].decode("utf8", errors="replace")
        choices = literal_tools(source, check.get("lang", "python"))
        if reason == "missing_git":
            # The existing Python repair also supports indirect Git fixtures.
            if not check.get("lang"):
                return
            choices &= {"git"}
        if len(choices) == 1:
            tools = sorted(choices)
    if check.get("lang") == "java":
        module = Path(test.as_posix().partition("src/test/java/")[0])
        folders.update({module / "src/main/resources", module / "src/test/resources"})
    matches = set()
    for name in names:
        source = files["repo/" + name.as_posix()].decode("utf8", errors="replace")
        for value in re.findall(r"""["'`]/?([\w./-]{1,390}\.(?:json|txt|toml|csv|ya?ml))["'`]""", source):
            for folder in folders:
                rel = posixpath.normpath((folder / value).as_posix())
                path = (prefix / rel).as_posix()
                if not data_name(path) or "repo/" + rel in files:
                    continue
                if (ex.root / path).is_file():
                    matches.add(path)
                    if len(matches) > 32:
                        return
    if not matches and reason == "file_missing":
        source = files["repo/" + test.as_posix()].decode("utf8", errors="replace")
        choices = literal_tools(source, check.get("lang", "python"))
        if len(choices) == 1:
            tools = sorted(choices)
    if matches or tools:
        return {"files": sorted(matches), "tools": tools}


def _with_tools(ex, check, tools, attempt, files):
    from . import reviewtools
    lang = check.get("lang", "python")
    image = ex._native_images[lang] if check.get("lang") else ex._review_image_id
    previous, mount = ex.st, ex._fixture_mount
    try:
        ex.st = ex.pol["settings"]
        volume = reviewtools.prepare(ex, lang, image, tools)
        if not volume:
            return None
        ex._fixture_mount = volume
        ex.st = previous
        return attempt(files)
    finally:
        ex.st, ex._fixture_mount = previous, mount


def run(ex, base, check, files, attempt):
    """Retry one bounded setup. Failed, dirty and counterfactual runs never teach."""
    root = ex.root
    explicit = "_setup" in check
    if isolated._hosted():
        if explicit:
            raise ValueError("Test setup proposals are local only.")
        return attempt(files)
    path = _path(ex, base, check)
    if explicit:
        updated, record = _apply(ex, base, check, files, check["_setup"])
        remember = path and not check.get("_substitute") and _clean(root)
    else:
        try:
            if not path or not path.is_file() or path.is_symlink() or path.stat().st_size > 65536:
                raise ValueError("No cached setup.")
            saved = json.loads(path.read_text())
            updated, record = _apply(ex, base, check, files, saved["plan"])
            if record != saved:
                raise ValueError("Stale setup.")
        except (KeyError, ValueError, OSError, TypeError, RuntimeError):
            result = attempt(files)
            if check.get("_substitute") or result.get("code") not in (
                    "collection_failed", "setup_failed", "test_incomplete", "dependency_missing",
                    "missing_git", "missing_tool", "file_missing"):
                return result
            try:
                plan = _discover(ex, base, check, files, result["code"])
                if not plan:
                    return result
                updated, record = _apply(ex, base, check, files, plan)
            except FixtureLimit:
                return {"code": "fixture_size"}
            except (KeyError, ValueError, OSError, TypeError, RuntimeError):
                return result
            remember = path and _clean(root)
            explicit = True
        else:
            remember = False
    tools = record["plan"].get("tools")
    result = _with_tools(ex, check, tools, attempt, updated) if tools else attempt(updated)
    if result is None:
        return {"code": "missing_git" if tools == ["git"] else "missing_tool"}
    used = "proposed" if explicit else "reused"
    if remember and result.get("state") == "test_passed" and _clean(root):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix("." + uuid4().hex)
            tmp.write_text(json.dumps(record))
            tmp.replace(path)
            used = "learned"
        except OSError:
            pass
    return {**result, "setup_used": used}
