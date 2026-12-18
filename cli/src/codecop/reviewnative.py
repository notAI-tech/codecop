"""Run project test selections through the existing local, offline package sandbox."""
from __future__ import annotations

import hashlib
from pathlib import Path

from . import exec as isolated, generalpackage, proofenv, reviewchecks, reviewprofile
from . import reviewnative_go, reviewnative_java, reviewnative_node, reviewnative_rust
from .proofs import change, items

_ADAPTERS = {"go": reviewnative_go, "java": reviewnative_java, "rust": reviewnative_rust, "node": reviewnative_node}
SUFFIXES = {k: generalpackage._SUFFIXES[k] for k in _ADAPTERS}
SUFFIXES["node"] += (".jsx", ".tsx")

# Only the parent reports a status. Project output, including test names and
# compiler diagnostics, stays inside the ephemeral container.
START = r"""
cc_nonce=$(cat /work/in/.nonce)
rm /work/in/.nonce
mkdir -p /work/tmp /work/home
export HOME=/work/home TMPDIR=/work/tmp
if test -d /fixture; then
    export PATH="$PATH:/fixture/usr/bin:/fixture/bin"
    for lib in /fixture/usr/lib /fixture/lib /fixture/usr/lib/*-linux-gnu /fixture/lib/*-linux-gnu; do
        if test -d "$lib"; then export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}$lib"; fi
    done
    if test -d /fixture/usr/lib/git-core; then
        export GIT_EXEC_PATH=/fixture/usr/lib/git-core GIT_TEMPLATE_DIR=/fixture/usr/share/git-core/templates
    fi
fi
cd /work/in/repo
rc=0
sh /work/in/native.sh >/dev/null 2>&1 || rc=$?
printf '@@CC_NATIVE@@ %s %s\n' "$cc_nonce" "$rc"
"""
_RESULTS = {0: {"state": "test_passed"}, 10: {"state": "assertion_failed"}, 11: {"code": "dependency_missing"},
            12: {"code": "setup_failed"}, 13: {"code": "skipped"}, 14: {"code": "missing_git"},
            16: {"code": "missing_tool"}, 17: {"code": "file_missing"}, 18: {"code": "java_access"}}


def read(out, nonce, limit):
    if len(out) <= limit:
        for rc, result in _RESULTS.items():
            if out == f"@@CC_NATIVE@@ {nonce} {rc}\n".encode():
                return {"ok": True, "data": dict(result),
                        "audit": {"network_calls": None, "writes_outside": None, "isolation": "container"}}


def inspect(root: Path, files: list[str]):
    rows = {}
    for lang, adapter in _ADAPTERS.items():
        paths = [p for p in files if p.endswith(SUFFIXES[lang]) and reviewchecks._source(root, p)
                 and all(generalpackage._safe(n) for n in Path(p).parts)]
        if not paths:
            continue
        try:
            for target in adapter.checks(root, paths):
                path, runner, selector = target["path"], target["runner"], target["selector"]
                if not reviewchecks._source(root, path) or not Path(path).is_relative_to(target["base"]):
                    continue
                fingerprint = hashlib.sha256((root / path).read_bytes()).hexdigest()
                ident = items.sha(lang, path, runner, selector)[:16]
                rows[ident] = dict(target, id=ident, fingerprint=fingerprint, lang=lang, runnable=True,
                                   state="untested", title=f"Run {runner} tests",
                                   detail=f"Run {selector} in an offline container.")
        except (OSError, ValueError, change.ChangeError, RecursionError):
            rows[lang] = reviewchecks._row(paths[0], 1, "unavailable", "Test selection incomplete",
                                          f"Could not inspect the {lang} package.")
    return list(rows.values())


def _attempt(ex, check, files, dev):
    lang = check["lang"]
    result = ex.run(op="review_native", plan={"package": True, "runner": check["runner"]},
                    snippet=_ADAPTERS[lang].launch(check), imports=[], proof_level="function",
                    extra_files=files, package_base=check["base"], dev=dev, lang=lang,
                    ref=check["path"] + ":" + str(check["line"]))
    if not result["ok"]:
        return {"code": result.get("code") or result.get("reason")}
    return result["result"]["data"]


def execute(root, check):
    lang = check["lang"]
    ex = reviewchecks._executor(root)
    if not isolated.allows(ex.level, "function") or isolated._hosted():
        return {"code": "level"}
    # A saved selector is a lookup key, never a command, package path or source list.
    target = next((r for r in inspect(root, [check["path"]]) if r.get("lang") == lang and
                   all(r.get(k) == check.get(k) for k in ("id", "selector", "runner", "line", "fingerprint", "base"))), None)
    if not target:
        return {"code": "source_missing"}
    if "_setup" in check:
        target["_setup"] = check["_setup"]
    images = ex._native_images
    if lang not in images:
        rt = isolated.runtime()
        if not rt:
            return {"code": "runtime_not_available"}
        image = isolated._sh([rt, "image", "inspect", "--format", "{{.Id}}", ex.st[lang + "_image"]], 60)
        images[lang] = image.stdout.decode().strip() if not image.returncode else ""
    if not images[lang]:
        return {"code": "image_missing"}
    base = root / target["base"]
    if ex.runs >= ex.st["max_runs"] or ex.seconds >= ex.st["max_seconds"]:
        return {"code": "budget_reached"}
    try:
        files = _sources(ex, target)
    except (OSError, ValueError):
        return {"code": "source_missing"}
    key = "repo/" + Path(target["path"]).relative_to(target["base"]).as_posix()
    if key not in files or hashlib.sha256(files[key]).hexdigest() != target["fingerprint"]:
        return {"code": "source_missing"}
    previous = ex.st
    ex.st = ex.pol["settings"]
    try:
        def run(staged):
            if lang != "node" or target.get("dev", True):
                return _attempt(ex, target, staged, True)
            # node:test itself ships in the stock runtime. A missing import may still
            # need declared development dependencies. Reuse the package retry policy.
            built = dict(lang=lang, base=target["base"], target=Path(target["path"]).relative_to(target["base"]),
                         review=target["fingerprint"] + images[lang], dev=False)
            return proofenv.baseline(ex, built, lambda: _attempt(ex, target, staged, built["dev"]))

        result = reviewprofile.run(ex, base, target, files, run)
        if result.get("code") == "file_missing":
            result["code"] = "setup_failed"
        return result
    finally:
        ex.st = previous


def _sources(ex, target):
    """Java and Rust share package trees. JS and Go stage a selection-specific subset."""
    lang, base = target["lang"], target["base"]
    key = (lang, base)
    if key in ex._review_files:
        return ex._review_files[key]
    limit = int(ex.st["max_input_mb"]) << 20
    sources = _ADAPTERS[lang].sources(ex.root, target, limit)
    tracked = set(change.git(ex.root, "--literal-pathspecs", "ls-files", "--cached", "--others",
                             "--exclude-standard", "-z", "--", base).split("\0"))
    files = {}
    for name, value in sources.items():
        rel = (Path(base) / name).as_posix()
        if rel not in tracked or not reviewchecks._source(ex.root, rel):
            raise ValueError("Package contains an unavailable source.")
        files["repo/" + name] = value.encode() if isinstance(value, str) else value
    if lang in ("rust", "java"):
        ex._review_files[key] = files
    return files
