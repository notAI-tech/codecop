"""Focused JS and TS tests. Only the offline container loads project code and test runners."""
from __future__ import annotations

import json
import posixpath
import re
import shlex
from pathlib import Path

from . import workspaces
from .archmap import slice as syntax
from .generalpackage import _regular, _safe
from .proofs.change import git

_EXT = {".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".cts", ".mts"}
_SKIP = {"node_modules", "coverage", "dist", "build", "vendor", "target"}
_TEST = re.compile(r"(?:^|[./_-])(?:test|spec)$|(?:^|/)(?:__tests__|tests?|spec)/", re.I)
_RUNNERS = {"node:test", "vitest", "jest"}


def _allowed(path):
    return (isinstance(path, str) and len(path) <= 400 and re.fullmatch(r"[\w./()@ +\[\]-]+", path)
            and all(part and _safe(part) and part not in _SKIP for part in path.split("/")))


def _paths(root, base):
    data = git(root, "--literal-pathspecs", "ls-files", "-z", "--cached", "--others",
               "--exclude-standard", "--", base.relative_to(root).as_posix())
    for path in sorted(set(data.split("\0"))):
        if not _allowed(path):
            continue
        file = root / path
        if file.suffix not in _EXT and file.name not in {"package.json", "tsconfig.json", "jsconfig.json"}:
            continue
        if _regular(file) and file.resolve() == file:
            yield file


def _test(path):
    return bool(path.suffix in _EXT and _TEST.search(path.with_suffix("").as_posix())
                and not path.name.endswith((".d.ts", ".test-d.ts", ".spec-d.ts")))


def _package(root, file):
    for parent in file.parents:
        if _regular(parent / "package.json") or parent == root:
            return parent
    raise ValueError("Test is outside the checkout.")


def _declared(package):
    try:
        doc = json.loads(workspaces._read(package / "package.json") or "{}")
        deps = set(doc.get("devDependencies", {})) | set(doc.get("dependencies", {}))
        return deps & {"vitest", "jest"}
    except (OSError, TypeError, ValueError, AttributeError, RecursionError):
        return set()


def _scan(file):
    """Inspect actual import declarations and test calls, never package scripts."""
    if file.stat().st_size > 2 << 20:
        raise ValueError("Node test file exceeds 2 MiB.")
    modules, lines = set(), []
    parser = syntax.parser("ts" if file.suffix in {".ts", ".cts", ".mts"} else "tsx")
    tree = parser.parse(file.read_bytes())
    for node in syntax._walk(tree.root_node):
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
        elif node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if not callee:
                continue
            name = callee.text.decode("utf8", "replace")
            if re.fullmatch(r"(?:it|test|describe|suite)(?:\.\w+)*", name):
                lines.append(node.start_point.row + 1)
            args = node.child_by_field_name("arguments")
            if name not in ("require", "import") or not args or not args.named_children:
                continue
            source = args.named_children[0]
        else:
            continue
        if source and source.type == "string":
            modules.add(source.text[1:-1].decode("utf8", "replace"))
    return modules, min(lines, default=0)


def _related(path, modules, changed):
    for name in modules:
        if name.startswith("."):
            imported = Path(posixpath.normpath((path.parent / name).as_posix()))
            if imported in changed:
                return True
            stem = imported.with_suffix("") if imported.suffix in _EXT else imported
            if any(p.with_suffix("") in (stem, stem / "index") for p in changed):
                return True
    return False


def checks(root: Path, paths: list[str]):
    root = Path(root).resolve()
    packages = {}
    for path in paths:
        file = root / path
        if not _allowed(path) or file.suffix not in _EXT or not _regular(file) or file.resolve() != file:
            continue
        package = _package(root, file)
        packages.setdefault(package, set()).add(file)
    for package, changed in packages.items():
        base = workspaces.base(root, package, "node")
        declared = _declared(package) or _declared(base)
        members = [m.as_posix() for m in workspaces.members(base, "node")]
        # Revalidating an individual test does not require rescanning every sibling.
        only_tests = all(_test(f.relative_to(package)) for f in changed)
        for file in sorted(changed) if only_tests else _paths(root, package):
            rel = file.relative_to(package)
            if not _test(rel) or _package(root, file) != package:
                continue
            modules, line = _scan(file)
            if file not in changed and not _related(file, modules, changed):
                continue
            if "node:test" in modules:
                runner = "node:test"
            elif "vitest" in modules:
                runner = "vitest"
            elif "@jest/globals" in modules:
                runner = "jest"
            elif len(declared) == 1 and line:
                runner = next(iter(declared))
            else:
                continue
            yield dict(path=file.relative_to(root).as_posix(), line=line or 1, runner=runner, selector=rel.as_posix(),
                       dev=runner != "node:test", base=base.relative_to(root).as_posix(),
                       member=package.relative_to(base).as_posix(), members=members)


def sources(root: Path, check: dict, limit: int):
    """Keep package layout intact, including TSX, test helpers and workspace members."""
    root = Path(root).resolve()
    base = root / check["base"]
    if (check["base"] != "." and not _allowed(check["base"])) or base.resolve() != base:
        raise ValueError("Invalid Node package path.")
    files = {}
    members = [p.as_posix() for p in workspaces.members(base, "node")]
    if members != check["members"] or not _allowed(check["path"]):
        raise ValueError("Node workspace changed.")
    package = _package(root, root / check["path"])
    if workspaces.base(root, package, "node") != base or package.relative_to(base).as_posix() != check["member"]:
        raise ValueError("Node test package changed.")
    packages = {base, *(base / p for p in members)}
    for file in _paths(root, base):
        if file != root / check["path"] and file.stem.endswith((".test", ".spec")):
            continue
        if _package(base, file) not in packages:
            continue
        limit -= file.stat().st_size
        if limit < 0:
            raise ValueError("Node package exceeds the execution input limit.")
        files[file.relative_to(base).as_posix()] = file.read_bytes()
    if (root / check["path"]).relative_to(base).as_posix() not in files:
        raise ValueError("Selected Node test is unavailable.")
    return files


# Repository code only runs in child processes. A zero exit alone cannot distinguish
# a test from a successful import or a suite with nothing selected.
_DRIVER = r"""
const fs = require('node:fs'), path = require('node:path');
const {runner, test, member, members} = JSON.parse(process.argv[2]);
const repo = process.cwd(), deps = process.env.CODECOP_NODE_DEPS;
const local = new Set();
function link(folder, name, dest) {
  const location = path.join(folder, 'node_modules', name);
  fs.mkdirSync(path.dirname(location), {recursive:true});
  fs.symlinkSync(dest, location, 'dir');
}
for (const folder of members) {
  const {name} = JSON.parse(fs.readFileSync(path.join(folder, 'package.json'), 'utf8'));
  if (typeof name === 'string' && /^(?:@[\w-][\w.-]*\/)?[\w-][\w.-]*$/.test(name)) {
    link(repo, name, path.resolve(folder));
    local.add(name);
  }
}
if (deps) {
  if (!/^\/deps\/w-[a-f0-9]+$/.test(deps)) process.exit(12);
  for (const folder of ['.', ...members]) {
    const modules = path.join(deps, folder, 'node_modules');
    if (!fs.existsSync(modules)) continue;
    for (const entry of fs.readdirSync(modules)) {
      if (entry.startsWith('.')) continue;
      const names = entry.startsWith('@')
        ? fs.readdirSync(path.join(modules,entry)).map(x=>entry+'/'+x) : [entry];
      for (const name of names)
        if (!local.has(name)) link(folder, name, path.join(modules, name));
    }
  }
}
process.chdir(member);
const target = path.resolve(test);
function reason(text) {
  if (/spawn(?:Sync)? git ENOENT|git: not found/i.test(text)) return 14;
  if (/spawn(?:Sync)? [a-zA-Z0-9_][a-zA-Z0-9_.+-]* ENOENT/.test(text)) return 16;
  if (/ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND|Cannot find (?:module|package)|Failed to resolve import/i.test(text)) return 11;
  if (/ENOENT|EACCES|EROFS|ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX/.test(text)) return 12;
}
if (runner === 'node:test') {
  const execArgv = /\.[cm]?ts$/.test(test) ? ['--experimental-transform-types'] : [];
  const stream = require('node:test').run({files:[test], execArgv});
  process.exitCode = 12;
  let passed = false, failed = false, skipped = false, issue, finished;
  stream.on('test:stderr', e => { issue ||= reason(e.message); });
  stream.on('test:pass', e => {
    if (e.skip || e.todo) skipped = true;
    else if (e.entryFile === target && e.details.type === 'test') passed = true;
  });
  stream.on('test:fail', e => {
    if (e.skip || e.todo) { skipped = true; return; }
    const error = e.details.error?.cause;
    issue ||= reason(String(error?.code) + ' ' + String(error?.message));
    if (e.entryFile === target && !e.todo && error?.code === 'ERR_ASSERTION') failed = true;
  });
  stream.on('test:summary', e => { if (!e.file) finished = e.success; });
  stream.on('end', () => {
    if (failed) process.exit(10);
    if (!finished) process.exit(issue || 12);
    process.exit(passed && !skipped ? 0 : 13);
  });
  stream.resume();
} else {
  const vitest = runner === 'vitest';
  const script = vitest ? 'vitest/vitest.mjs' : 'jest/bin/jest.js';
  const bin = [process.cwd(), repo].map(d => path.join(d, 'node_modules', script)).find(f => fs.existsSync(f));
  if (!bin) process.exit(11);
  const report = '/work/tests.json';
  const args = vitest
    ? ['run', './'+test, '--reporter=json', '--outputFile='+report, '--maxWorkers=1', '--no-file-parallelism']
    : ['--ci', '--runInBand', '--no-cache', '--json', '--outputFile='+report, '--runTestsByPath', './'+test];
  const run = require('node:child_process').spawnSync(process.execPath, [bin, ...args], {encoding:'utf8'});
  let results;
  try { results = JSON.parse(fs.readFileSync(report, 'utf8')); }
  catch { process.exit(reason(run.stderr + run.stdout) || 12); }
  const selected = results.testResults?.find(t => t.name === target);
  if (!selected) process.exit(results.testResults?.length === 0 ? 13 : 12);
  const assertions = selected.assertionResults || [];
  const failures = assertions.filter(t => t.status === 'failed');
  if (failures.length) {
    const codes = failures.map(f => reason(JSON.stringify(f)) || 10);
    process.exit(codes.includes(10) ? 10 : codes[0]);
  }
  if (run.status === 0 && results.success && selected.status === 'passed')
    process.exit(assertions.length && assertions.every(t => t.status === 'passed') ? 0 : 13);
  process.exit(reason(selected.message) || (selected.status === 'failed' ? 12 : 13));
}
"""


def launch(check: dict) -> str:
    runner, test = check["runner"], check["selector"]
    member, members = check.get("member", "."), check.get("members", [])
    if (runner not in _RUNNERS or not _allowed(test) or not _test(Path(test))
            or (check["base"] != "." and not _allowed(check["base"]))
            or (member != "." and member not in members) or not all(_allowed(m) for m in members)
            or (Path(check["base"]) / member / test).as_posix() != check["path"]):
        raise ValueError("Invalid Node test selection.")
    plan = json.dumps(dict(runner=runner, test=test, member=member, members=members))
    return "exec node - " + shlex.quote(plan) + " <<'CODECOP_NODE'\n" + _DRIVER + "\nCODECOP_NODE\n"
