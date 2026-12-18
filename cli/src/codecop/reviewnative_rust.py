"""Run library, binary and integration tests for one Cargo workspace member."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex

from . import generalpackage as package, rustpackage

_TEST = re.compile(rb"(?m)^[ \t]*#\[\s*(?:\w+::)*test\b")


def _candidates(crate, changed):
    yield changed
    for directory, dirs, names in os.walk(crate):
        parent = Path(directory)
        dirs[:] = sorted(n for n in dirs if package._safe(n) and n not in package._SKIP - {"test", "tests"}
                         and n != "benches" and not (parent / n).is_symlink()
                         and not (parent / n / "Cargo.toml").exists())
        for name in sorted(names):
            file = parent / name
            if name.endswith(".rs") and file != changed and package._safe(name) and package._regular(file):
                yield file


def _manifest(check):
    manifest = check["manifest"]
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*Cargo\.toml", manifest):
        raise ValueError("Expected one Cargo manifest")
    return manifest


def checks(root: Path, paths: list[str]):
    root = root.resolve()
    seen = set()
    for path in paths:
        file = root / path
        if (not path.endswith(".rs") or Path(path).is_absolute()
                or not all(package._safe(p) and p not in {"examples", "benches", "target"} for p in Path(path).parts)):
            continue
        if not file.is_relative_to(root) or file.resolve() != file or not package._regular(file):
            continue
        base = rustpackage.base(root, file)
        if base is None:
            continue
        crate = next(d for d in file.parents if package._regular(d / "Cargo.toml"))
        if crate in seen:
            continue
        seen.add(crate)
        manifest = (crate / "Cargo.toml").relative_to(base).as_posix()
        for candidate in _candidates(crate, file):
            if candidate.stat().st_size > 1 << 20:
                continue
            text = candidate.read_bytes()
            if match := _TEST.search(text):
                row = dict(path=candidate.relative_to(root).as_posix(), line=text.count(b"\n", 0, match.start()) + 1,
                           base=base.relative_to(root).as_posix(), runner="cargo", manifest=manifest)
                yield dict(row, selector="cargo test --tests --manifest-path " + _manifest(row))
                break


def sources(root: Path, check: dict, limit: int):
    root = root.resolve()
    base, target = root / check["base"], root / check["path"]
    if target.resolve() != target or not target.is_relative_to(root) or rustpackage.base(root, target) != base:
        raise ValueError("Cargo package changed")
    if next(d for d in target.parents if package._regular(d / "Cargo.toml")) != (base / _manifest(check)).parent:
        raise ValueError("Mismatched Cargo package")
    files = rustpackage._tree(base, limit, False, native=True)
    if _manifest(check) not in files or target.relative_to(base).as_posix() not in files:
        raise ValueError("Missing Cargo test input")
    return files


def launch(check: dict) -> str:
    return r"""
set -eu
export CARGO_HOME=/work/cargo CARGO_TARGET_DIR=/work/target CARGO_NET_OFFLINE=true
export CARGO_BUILD_JOBS=2 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0
mkdir -p "$CARGO_HOME"
if test -d /deps/cargo; then
    cp -r /deps/cargo/. "$CARGO_HOME"/
    if ! test -f Cargo.lock; then cp /deps/cargo/project.lock Cargo.lock; fi
fi
set --
if test -f Cargo.lock; then set -- --locked; fi
if cargo test --offline --quiet --tests "$@" --manifest-path """ + shlex.quote(_manifest(check)) + r""" >/work/tests 2>&1; then
    grep -Eq '^test result: ok.*; [1-9][0-9]* ignored;' /work/tests && exit 13
    grep -Eq '^test result: ok\. [1-9][0-9]* passed;' /work/tests && exit 0
    exit 13
fi
grep -Eq 'git: not found|git.*executable file not found' /work/tests && exit 14
grep -Eiq 'no such file or directory|os error 2\b' /work/tests && exit 17
grep -Eq '^test result: FAILED\. [0-9]+ passed; [1-9][0-9]* failed;' /work/tests && exit 10
grep -Eq 'no matching package named|failed to download|failed to get .* as a dependency' /work/tests && exit 11
exit 12
"""
