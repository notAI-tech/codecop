"""Reuse dependency choices learned by running a target in an offline package.

A record selects only a declared dependency group. The normal policy, budget,
manifest resolver and isolated package runner still apply on every execution.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import uuid

from . import exec as X, generalnode, nodedeps, pythondeps, statedir


def _path(root: Path, target: str) -> Path:
    key = hashlib.sha256(target.encode()).hexdigest()
    return statedir.repo_dir(root) / "package-setups" / (key + ".json")


def _identity(base: Path, prefix: str, lang: str, st: dict) -> str:
    from .generalpackage import _DEPENDENCIES
    image = st["image" if lang == "python" else lang + "_image"]
    index = st["index_url"] if lang == "python" else st["npm_registry"] if lang == "node" else ""
    inputs = [prefix, lang, image, index, _DEPENDENCIES[lang].identity(base)]
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _load(path: Path, key: str) -> str:
    try:
        record = json.loads(path.read_text(encoding="utf8"))
        if record.get("identity") == key and record.get("profile") in ("runtime", "development"):
            return record["profile"]
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return ""


def _save(path: Path, key: str, profile: str) -> bool:
    tmp = path.with_suffix("." + uuid.uuid4().hex)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"identity": key, "profile": profile}), encoding="utf8")
        tmp.replace(path)
        return True
    except OSError:
        return False


def setup_context(root: Path, target: str) -> str:
    """A bounded setup hint for the next agent. Never replay text from a cache."""
    from .generalpackage import _base
    try:
        root = Path(root)
        path = _path(root, target)
        if X._hosted() or not path.is_file():
            return ""
        policy = X.policy(root)
        if not policy["settings"]["install"] or not X.allows(policy["level"], "function"):
            return ""
        base = _base(root, {"function_at": target + ":1"})
        if not base:
            return ""
        lang = generalnode.lang_of(target)
        profile = _load(path, _identity(base, base.relative_to(root).as_posix(), lang, policy["settings"]))
        if profile:
            mode = " with development dependencies" if profile == "development" else ""
            return f"A previous offline {lang} package scenario ran on this target{mode}. CodeCop prepares dependencies automatically."
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return ""


def baseline(ex, built, attempt):
    """Reuse a successful development retry for this target, including for its repair."""
    lang = built["lang"]
    review = built.get("review")
    if X._hosted() or (not ex.st["install"] and not review) or not X.allows(ex.level, "function"):
        return _attempt(ex, built, attempt, False)
    try:
        prefix = built["base"]
        target = (Path(prefix) / built["target"]).as_posix()
        path = _path(ex.root, "review:" + target if review else target)
        key = _identity(ex.root / prefix, prefix, lang, ex.st)
        if review:
            key = hashlib.sha256((key + review).encode()).hexdigest()
        previous = _load(path, key)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return _attempt(ex, built, attempt, False)
    prefer_dev = previous == "development" and lang in ("python", "node")
    result = _attempt(ex, built, attempt, prefer_dev)
    profile = "development" if built.get("dev") else "runtime"
    examples = ((result.get("result") or {}).get("data") or {}).get("examples")
    confirmed = result.get("ok") and examples and not (result.get("ran") or {}).get("dependency_problem")
    if review:
        from .reviewprofile import _clean
        confirmed = result.get("state") == "test_passed" and (previous or built.get("dev")) and _clean(ex.root)
        if built.get("dev") and previous == profile:
            result = dict(result, setup_used="reused")
    if confirmed and previous != profile:
        saved = _save(path, key, profile)
        if review and saved and built.get("dev"):
            result = dict(result, setup_used="learned")
    return result


def _attempt(ex, built, attempt, prefer_dev):
    if prefer_dev:
        built["dev"] = True
        if built.get("log"):
            built["log"]("Reusing the development dependencies that worked for this target")
    result = attempt()
    lang = built["lang"]
    if lang not in ("python", "node") or (not ex.st["install"] and not built.get("review")) or result.get("ok"):
        return result
    if prefer_dev:
        # A stale preference must never prevent a runtime-only scenario from running.
        if result.get("code") in ("dependency_missing", "import_failed"):
            built["dev"] = False
            return attempt()
        return result
    if result.get("code") == "dependency_missing":
        base = ex.root / built["base"]
        try:
            more = (pythondeps.resolve(base, dev=False) != pythondeps.resolve(base)
                    if lang == "python" else nodedeps.needs_dev_retry(base, native=bool(built.get("review"))))
        except (ValueError, OSError):
            return result
        if more:
            built["dev"] = True
            return attempt()
    return result
