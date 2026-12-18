"""Run the changed Go package's own tests, using the existing module and stdlib caches."""
from __future__ import annotations

from pathlib import Path
import re
import shlex

from . import generalpackage as package

_TEST = re.compile(rb"(?m)^func[ \t]+(?:Test(?:[^a-z\s(]\w*)?|Example\w*|Fuzz\w*)\s*\(")


def _target(check):
    directory = Path(check["path"]).parent.relative_to(check["base"])
    if any(not re.fullmatch(r"[\w.-]+", part) or not package._safe(part) or "..." in part
           for part in directory.parts):
        raise ValueError("Expected one Go package")
    return "." if directory == Path(".") else "./" + directory.as_posix()


def checks(root: Path, paths: list[str]):
    root = root.resolve()
    seen = set()
    for path in paths:
        if not path.endswith(".go") or "vendor" in Path(path).parts:
            continue
        directory = (root / path).parent
        if directory in seen:
            continue
        base = package._base(root, {"function_at": path + ":1"})
        if base is None:
            continue
        seen.add(directory)
        partner = (root / path).stem + "_test.go"
        candidates = sorted(directory.glob("*_test.go"), key=lambda p: (p != root / path, p.name != partner, p.name))
        for file in candidates:
            if (file.name.startswith("_") or not package._regular(file) or not package._safe(file.name)
                    or file.stat().st_size > 1 << 20):
                continue
            text = file.read_bytes()
            if match := _TEST.search(text):
                row = dict(path=file.relative_to(root).as_posix(), line=text.count(b"\n", 0, match.start()) + 1,
                           base=base.relative_to(root).as_posix(), runner="go")
                yield dict(row, selector="go test " + _target(row))
                break


def sources(root: Path, check: dict, limit: int):
    root = root.resolve()
    base, target = root / check["base"], root / check["path"]
    if package._base(root, {"function_at": check["path"] + ":1"}) != base:
        raise ValueError("Go package changed")
    files = {}
    for path in target.parent.glob("*_test.go"):
        if path.name.startswith((".", "_")):
            continue
        if not package._regular(path) or not package._safe(path.name):
            raise ValueError("Unsafe Go test input")
        limit -= path.stat().st_size
        if limit < 0 or len(files) >= 4000:
            raise ValueError("Go tests exceed the input limit")
        files[path.relative_to(base).as_posix()] = path.read_bytes()
    if target.relative_to(base).as_posix() not in files:
        raise ValueError("Missing Go test input")
    files.update(package._sources(base, "go", limit))
    return files


def launch(check: dict) -> str:
    # Package-only pass/skip events also occur for an empty test binary.
    return r"""
set -eu
export PATH=/usr/local/go/bin:$PATH GOENV=off GOTOOLCHAIN=local GOTELEMETRY=off
export GOPROXY=off GOSUMDB=off GOVCS='*:off' CGO_ENABLED=0 GOMAXPROCS=2
export GOCACHE=/work/gocache GOPATH=/work/gopath GOTMPDIR=/work/tmp
mkdir -p "$GOCACHE" "$GOPATH"
if test -d "${CODECOP_GOCACHE:-}"; then cp -r "$CODECOP_GOCACHE"/. "$GOCACHE"/; fi
if test -d /deps/modules; then export GOMODCACHE=/deps/modules; fi
if go test -count=1 -json """ + shlex.quote(_target(check)) + r""" >/work/tests 2>&1; then
    grep -q '"Action":"skip","Package":"[^"]*","Test":"' /work/tests && exit 13
    grep -q '"Action":"pass","Package":"[^"]*","Test":"' /work/tests && exit 0
    exit 13
fi
grep -Eq 'git: not found|git.*executable file not found' /work/tests && exit 14
grep -Fq 'executable file not found' /work/tests && exit 16
grep -Eiq 'no such file or directory|os error 2\b' /work/tests && exit 12
grep -q '"Action":"fail","Package":"[^"]*","Test":"' /work/tests && exit 10
grep -Eq 'GOPROXY=off|missing go.sum entry|cannot find module providing|no required module provides' /work/tests && exit 11
exit 12
"""
