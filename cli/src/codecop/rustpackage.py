"""Cargo library verification. Only manifest data reaches the download container.

The offline container compiles the original library and a separate client. A Cargo
workspace keeps its root lockfile and the relative paths between member crates.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tomllib
import zlib
from pathlib import Path

from .depinstall import install
from .depvolume import package_name

IMAGE = "rust:1-bookworm"
SNIPPET = "scenario.rs"

# A fixed command, mirrored in the hosted runner. Cargo fetch never builds a
# package. Recheck the payload here and synthesize empty library targets instead
# of forwarding build scripts, source code, .cargo config or a toolchain file.
CARGO_SCRIPT = r"""
set -eu
if test -d /cache/cargo; then echo cached; exit 0; fi
mkdir /tmp/project
cd /tmp/project
python3 -I - "$1" <<'PYTHON'
import base64,json,re,sys,tomllib,zlib
from pathlib import Path
blob=zlib.decompressobj().decompress(base64.b64decode(sys.argv[1],validate=True),4194305)
if len(blob)>4194304: sys.exit(2)
def check(obj):
    if isinstance(obj,list):
        for v in obj: check(v)
    elif isinstance(obj,dict):
        if {"git","registry","registry-index"} & obj.keys(): sys.exit(2)
        for v in obj.values(): check(v)
for name,text in json.loads(blob).items():
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*Cargo\.toml|Cargo\.lock",name): sys.exit(2)
    p=Path(name)
    doc=tomllib.loads(text)
    if name=="Cargo.lock":
        for pkg in doc.get("package",[]):
            if pkg.get("source","registry+https://github.com/rust-lang/crates.io-index")!="registry+https://github.com/rust-lang/crates.io-index": sys.exit(2)
    else:
        check(doc)
        if "package" in doc:
            (p.parent/"src").mkdir(parents=True,exist_ok=True)
            (p.parent/"src/lib.rs").touch()
            for kind,folder in (("bin","src/bin"),("bench","benches"),("example","examples"),("test","tests")):
                for target in doc.get(kind,[]):
                    if "path" in target: continue
                    if not re.fullmatch(r"[A-Za-z0-9_-]+",target["name"]): sys.exit(2)
                    (p.parent/folder).mkdir(parents=True,exist_ok=True)
                    (p.parent/folder/(target["name"]+".rs")).touch()
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(text)
PYTHON
export HOME=/tmp CARGO_HOME="$(mktemp -d /cache/fetch.XXXXXXXX)"
trap 'rm -rf "$CARGO_HOME"' EXIT
set --
if test -f Cargo.lock; then set -- --locked; fi
cargo fetch "$@" --target "$(rustc -vV | sed -n 's/^host: //p')"
cp Cargo.lock "$CARGO_HOME/project.lock"
chmod 755 "$CARGO_HOME"
mv -T "$CARGO_HOME" /cache/cargo || test -d /cache/cargo
"""

START = r"""
cd /work/in/repo
mkdir -p /work/cargo /work/tmp /work/home
export CARGO_HOME=/work/cargo CARGO_TARGET_DIR=/work/target CARGO_NET_OFFLINE=true
export CARGO_BUILD_JOBS=2 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 TMPDIR=/work/tmp
if test -d /deps/cargo; then
    cp -r /deps/cargo/. /work/cargo/
    if ! test -f Cargo.lock; then cp /deps/cargo/project.lock Cargo.lock; fi
fi
manifest=$(cat /work/in/manifest)
lib=$(cat /work/in/library)
source=$(cat /work/in/source)
set --
if test -f Cargo.lock; then set -- --locked; fi
cargo build --offline --quiet --lib --manifest-path "$manifest" "$@"
artifact="/work/target/debug/lib$lib"
tr " " "\n" < "$artifact.d" | grep -F -x -q "/work/in/repo/$source" || {
    echo "The selected source was not compiled into the Rust library" >&2
    exit 1
}
set -- -L dependency=/work/target/debug/deps
for out in /work/target/debug/build/*/*/out; do
    if test -d "$out"; then set -- "$@" -L "dependency=$out"; fi
done
rustc --edition=2021 -D unused-crate-dependencies --extern "subject=$artifact.rlib" "$@" /work/in/scenario.rs -o /work/scenario
run_case() { /work/scenario; }
"""


def _read(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("Cannot read the Cargo manifest") from None


def base(root: Path, target: Path) -> Path | None:
    """Find the owning crate and any enclosing Cargo workspace."""
    from .generalpackage import _regular
    crate = None
    for directory in target.parents:
        if not directory.is_relative_to(root):
            break
        manifest = directory / "Cargo.toml"
        if not _regular(manifest):
            continue
        try:
            if manifest.stat().st_size > 1 << 20:
                return None
            doc = _read(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if crate is None:
            if "package" not in doc:
                return None
            crate = directory
        if "workspace" in doc:
            return directory
    return crate


def _tree(base: Path, limit: int, manifests: bool, *, native=False) -> dict[str, str]:
    from .generalpackage import _regular, _safe, _SKIP
    skip = _SKIP - {"test", "tests", "examples"} if native else _SKIP
    result = {}
    for d, dirs, names in os.walk(base):
        dirs[:] = sorted(n for n in dirs if _safe(n) and n not in skip and not (Path(d) / n).is_symlink())
        for name in sorted(names):
            path = Path(d) / name
            rel = path.relative_to(base).as_posix()
            if name != "Cargo.toml" and rel != "Cargo.lock":
                if manifests or not (name.endswith(".rs") or name.lower() == "readme.md"):
                    continue
            if not _safe(name) or not _regular(path):
                continue
            limit -= path.stat().st_size
            if limit < 0 or len(result) >= 4000:
                raise ValueError("Cargo workspace exceeds the package input limit")
            result[rel] = path.read_text(encoding="utf-8")
    return result


def sources(base: Path, limit: int) -> dict[str, str]:
    return _tree(base, limit, False)


def _library(rel: str, files: dict) -> tuple[str, str]:
    manifest = next(((p / "Cargo.toml").as_posix() for p in Path(rel).parents if (p / "Cargo.toml").as_posix() in files), None)
    if not manifest:
        raise ValueError("No Cargo manifest for this source")
    doc = _read(files[manifest])
    lib = doc.get("lib", {})
    name = lib.get("name") or doc["package"]["name"].replace("-", "_")
    if not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", name) or lib.get("proc-macro"):
        raise ValueError("Expected a Rust library with a public API")
    return manifest, name


def files(rel: str, files: dict) -> dict[str, str]:
    manifest, name = _library(rel, files)
    return {"manifest": manifest, "library": name, "source": rel}


def prompt(base: Path, rel: str) -> str:
    return ("Rust: the real Cargo library is imported as subject. Write fn scenario(c: &str) -> String. "
            "c contains the raw JSON for a single case. Return valid JSON text, e.g. "
            "subject::cost(c.parse::<i32>().unwrap()).to_string() for an integer. "
            "Use simple JSON inputs, std and subject:: only. No fn main, println!, external crates or mocks.")


def driver(driver: str, rel: str, files: dict) -> str:
    _library(rel, files)
    if not (re.search(r"\bfn\s+scenario\s*\(", driver) and re.search(r"\bsubject\s*::", driver)) or re.search(
            r"\b(?:fn\s+main\b|mod\s+subject\b|as\s+subject\b|include\s*!)", driver):
        raise ValueError("Define fn scenario(c: &str) -> String calling subject:: from the real library")
    return driver + r"""

fn main() {
    let input = std::io::read_to_string(std::io::stdin()).unwrap();
    println!("{}", scenario(input.trim()));
}
"""


def _payload(base):
    data = _tree(base, 4 << 20, True)
    raw = json.dumps(data, ensure_ascii=False).encode()
    payload = base64.b64encode(zlib.compress(raw)).decode()
    if len(raw) > 4 << 20 or len(payload) > 120000:
        raise ValueError("Cargo manifests exceed the installer input limit")
    return data, payload


def identity(base: Path) -> str:
    return hashlib.sha256((CARGO_SCRIPT + START + _payload(base)[1]).encode()).hexdigest()


def prepare(ex, base: Path, *, dev=False):
    data, payload = _payload(base)
    if not any(re.search(r"(?m)^\s*\[[^\n]*dependencies\b", value) for name, value in data.items() if name.endswith(".toml")):
        return "", ""
    image = ex.st["rust_image"]
    key = hashlib.sha256((CARGO_SCRIPT + image + payload).encode()).hexdigest()[:32]
    volume = package_name(f"{ex.st['cache_volume']}-cargo-{key}")
    rc, _, _ = install(ex, volume, image, ["sh", "-c", CARGO_SCRIPT, "cargo", payload], {}, "cargo")
    if rc:
        raise ValueError("Cargo fetch failed, check the lockfile and crates.io dependencies")
    return volume, "cargo"
