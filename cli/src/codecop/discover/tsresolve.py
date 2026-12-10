"""TypeScript / JavaScript module resolution, shared by the call-site extractor and the call graph.

Turns an import specifier into a file of the repo: relative paths, `tsconfig.json`
`paths` and `baseUrl`, `package.json` `"imports"` (`#lib/x`), and workspace packages (`@acme/shared`, found through the
`package.json` files of the repo). Nothing outside the repo is resolved, and nothing
is executed: `package.json` and `tsconfig.json` are read as data.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
SOURCE_EXTS = frozenset(EXTS)
TS_ONLY = (".ts", ".mts", ".cts")
# `import x from "./a.js"` in a TypeScript ESM project names the compiled file: the source is a.ts
JS_TO_TS = {".js": (".ts", ".tsx"), ".mjs": (".mts",), ".cjs": (".cts",), ".jsx": (".tsx",)}
BUILD_DIRS = ("dist", "build", "lib", "out", "esm", "cjs")
CONFIG_READ_LIMIT = 400_000      # a package.json or tsconfig.json larger than this is not a hand-written one

_COMMENT = re.compile(r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/', re.S)
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def load_json(path: Path) -> dict:
    """JSON with comments and trailing commas (tsconfig). {} when unreadable."""
    try:
        if path.stat().st_size > CONFIG_READ_LIMIT:
            return {}
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        try:
            data = json.loads(_TRAILING_COMMA.sub(r"\1", _COMMENT.sub(lambda m: m.group(1) or "", text)))
        except ValueError:
            return {}
    return data if isinstance(data, dict) else {}


def _norm(path: str) -> str:
    out = os.path.normpath(path).replace(os.sep, "/")
    return "" if out == "." else out


class Resolver:
    def __init__(self, root: Path, files: list[str]):
        self.root = root
        self.files = set(files)
        self.dirs: set[str] = {""}
        for f in files:
            d = os.path.dirname(f)
            while d and d not in self.dirs:
                self.dirs.add(d)
                d = os.path.dirname(d)
        self._cache: dict[tuple[str, str], str | None] = {}
        self._tsconfig: dict[str, tuple[str, list[tuple[str, list[str]]]] | None] = {}
        self._pkg_json: dict[str, dict | None] = {}
        self.packages: dict[str, str] = {}          # workspace package name -> directory
        for d in sorted(self.dirs):
            name = (self.package_json(d) or {}).get("name")
            if isinstance(name, str) and name:
                self.packages.setdefault(name, d)

    # ---- configuration files --------------------------------------------------
    def package_json(self, d: str) -> dict | None:
        got = self._pkg_json.get(d, False)
        if got is False:
            p = self.root / d / "package.json"
            got = load_json(p) if p.is_file() else None
            self._pkg_json[d] = got or None
        return got or None

    def nearest_package(self, rel: str) -> tuple[str, dict] | None:
        d = os.path.dirname(rel)
        while True:
            pkg = self.package_json(d)
            if pkg is not None:
                return d, pkg
            if not d:
                return None
            d = os.path.dirname(d)

    def _tsconfig_at(self, d: str, depth: int = 0) -> tuple[str, list[tuple[str, list[str]]]] | None:
        """(base directory, [(pattern, targets)]) of the tsconfig.json / jsconfig.json in `d`, following `extends`."""
        if d in self._tsconfig:
            return self._tsconfig[d]
        self._tsconfig[d] = None
        for name in ("tsconfig.json", "jsconfig.json"):
            p = self.root / d / name
            if not p.is_file():
                continue
            got = self._read_tsconfig(d, name, depth)
            if got is not None:
                self._tsconfig[d] = got
                break
        return self._tsconfig[d]

    def _read_tsconfig(self, d: str, name: str, depth: int) -> tuple[str, list[tuple[str, list[str]]]] | None:
        data = load_json(self.root / d / name)
        opts = data.get("compilerOptions") if isinstance(data.get("compilerOptions"), dict) else {}
        base = opts.get("baseUrl")
        paths = opts.get("paths") if isinstance(opts.get("paths"), dict) else None
        if paths is None and base is None:
            ext = data.get("extends")
            ext = ext[0] if isinstance(ext, list) and ext else ext
            if isinstance(ext, str) and ext.startswith(".") and depth < 4:
                target = _norm(os.path.join(d, ext))
                if not target.endswith(".json"):
                    target += ".json"
                if (self.root / target).is_file():
                    return self._read_tsconfig(os.path.dirname(target), os.path.basename(target), depth + 1)
            return None
        base_dir = _norm(os.path.join(d, base)) if isinstance(base, str) else d
        rules: list[tuple[str, list[str]]] = []
        for pattern, targets in (paths or {}).items():
            if isinstance(pattern, str) and isinstance(targets, list):
                rules.append((pattern, [t for t in targets if isinstance(t, str)]))
        rules.sort(key=lambda r: -len(r[0].split("*")[0]))
        if isinstance(base, str):
            rules.append(("*", ["*"]))          # baseUrl alone makes `import "lib/x"` resolve from it
        return base_dir, rules

    # ---- files ------------------------------------------------------------------
    def as_file(self, path: str) -> str | None:
        """A path without (or with) an extension -> the source file it names."""
        path = _norm(path)
        if path.startswith(".."):
            return None
        if path in self.files:
            return path
        stem, ext = os.path.splitext(path)
        for alt in JS_TO_TS.get(ext, ()):
            if stem + alt in self.files:
                return stem + alt
        for e in EXTS:
            if path + e in self.files:
                return path + e
        if path in self.dirs or path == "":
            for e in EXTS:
                cand = (path + "/" if path else "") + "index" + e
                if cand in self.files:
                    return cand
        return None

    def _package_entry(self, d: str, sub: str) -> str | None:
        pkg = self.package_json(d) or {}
        if sub:
            cands = [sub, "src/" + sub]
            exports = pkg.get("exports")
            if isinstance(exports, dict):
                cands = self._export_targets(exports.get("./" + sub)) + cands
                for key, value in exports.items():      # "./*": "./src/*.ts"
                    if isinstance(key, str) and key.endswith("/*") and ("./" + sub).startswith(key[:-1]):
                        rest = ("./" + sub)[len(key) - 1:]
                        cands = [t.replace("*", rest) for t in self._export_targets(value)] + cands
        else:
            cands = []
            exports = pkg.get("exports")
            if isinstance(exports, dict):
                cands += self._export_targets(exports.get(".", exports))
            elif isinstance(exports, str):
                cands.append(exports)
            cands += [pkg.get(k) for k in ("source", "types", "typings", "module", "main") if isinstance(pkg.get(k), str)]
            cands += ["src/index", "index", "src/main", "lib/index"]
        for c in cands:
            c = c.lstrip("./")
            for variant in self._source_variants(c):
                hit = self.as_file((d + "/" if d else "") + variant)
                if hit is not None:
                    return hit
        return None

    @staticmethod
    def _export_targets(value) -> list[str]:
        if isinstance(value, str):
            return [value]
        out: list[str] = []
        if isinstance(value, dict):
            for key in ("source", "types", "import", "default", "require", "node"):
                out += Resolver._export_targets(value.get(key))
        return out

    @staticmethod
    def _source_variants(path: str) -> list[str]:
        """`dist/index.js` is built from `src/index.ts`: try the path as written, then its source."""
        stem = re.sub(r"\.d\.(ts|mts|cts)$", "", path)
        stem = stem if stem != path else os.path.splitext(path)[0] if os.path.splitext(path)[1] in SOURCE_EXTS else path
        out = [path, stem]
        parts = stem.split("/")
        if parts and parts[0] in BUILD_DIRS:
            out += ["/".join(["src"] + parts[1:]), "/".join(parts[1:])]
            if len(parts) > 2 and parts[1] in ("src", "esm", "cjs"):
                out += ["/".join(["src"] + parts[2:])]
        return [o for o in out if o]

    def _subpath_import(self, d: str, spec: str) -> str | None:
        """`import { db } from "#lib/server/db.js"`: Node subpath imports, the `"imports"` map of the nearest
        package.json only (`"#lib/*": "./src/lib/*"`, or a map of conditions)."""
        near = self.nearest_package(d + "/x")
        imports = near[1].get("imports") if near else None
        if not isinstance(imports, dict):
            return None
        best = None
        for key, value in imports.items():
            if not isinstance(key, str):
                continue
            if key == spec:
                best = (len(key) + 1, "", value)
                break
            pre, star, post = key.partition("*")
            if star and spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post) and \
                    (best is None or len(pre) > best[0]):
                best = (len(pre), spec[len(pre): len(spec) - len(post)], value)
        if best is None:
            return None
        targets = [t for v in (best[2] if isinstance(best[2], list) else [best[2]]) for t in self._export_targets(v)]
        for t in targets:
            if not t.startswith("./"):
                continue        # a bare target names a dependency, outside the repo
            for variant in self._source_variants(t[2:].replace("*", best[1])):
                hit = self.as_file((near[0] + "/" if near[0] else "") + variant)
                if hit is not None:
                    return hit
        return None

    def resolve(self, from_rel: str, spec: str) -> str | None:
        """The repo file that `import ... from spec` in `from_rel` names, or None for an outside module."""
        key = (os.path.dirname(from_rel), spec)
        if key in self._cache:
            return self._cache[key]
        got = self._resolve(key[0], spec)
        self._cache[key] = got
        return got

    def _resolve(self, d: str, spec: str) -> str | None:
        spec = spec.split("?")[0]
        if not spec:
            return None
        if spec.startswith("."):
            return self.as_file(os.path.join(d, spec))
        if spec.startswith("/"):
            return None
        if spec.startswith("#"):
            return self._subpath_import(d, spec)
        # tsconfig paths of the nearest config that has any
        cur = d
        while True:
            cfg = self._tsconfig_at(cur)
            if cfg is not None:
                base_dir, rules = cfg
                for pattern, targets in rules:
                    if "*" in pattern:
                        pre, _, post = pattern.partition("*")
                        if not (spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post)):
                            continue
                        star = spec[len(pre): len(spec) - len(post)] if post else spec[len(pre):]
                    elif pattern == spec:
                        star = ""
                    else:
                        continue
                    for t in targets:
                        hit = self.as_file(os.path.join(base_dir, t.replace("*", star)))
                        if hit is not None:
                            return hit
                break
            if not cur:
                break
            cur = os.path.dirname(cur)
        # workspace packages: "@acme/shared", "@acme/shared/src/server"
        parts = spec.split("/")
        name = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
        pkg_dir = self.packages.get(name)
        if pkg_dir is not None:
            return self._package_entry(pkg_dir, "/".join(parts[2:] if spec.startswith("@") else parts[1:]))
        # "~/x" and "@/x" without a tsconfig entry: the conventional source roots of the package
        if spec.startswith(("~/", "@/")):
            near = self.nearest_package(d + "/x")
            base = near[0] if near else ""
            for sub in ("src", "", "app"):
                hit = self.as_file(os.path.join(base, sub, spec[2:]))
                if hit is not None:
                    return hit
        return None
