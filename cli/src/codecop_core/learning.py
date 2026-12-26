"""Example-backed, line-oriented project learnings."""
import re
import subprocess
from dataclasses import replace
from hashlib import sha256
from time import monotonic

import regex

from . import frozen
from .contracts import ASPECTS, Item, Learning, Match, Ref, Validation
from .scope import read

_ALL_LIMIT = 10
_ERRORS = (ValueError, OSError, subprocess.CalledProcessError, TimeoutError,
           regex.error, OverflowError, RecursionError)


def _compile(pattern):
    # Counted repeats can expand before the engine's search timeout starts.
    if len(pattern) > 512 or re.search(
            r"\{\d{4}|,\d{4,}\}|\)\{[0-9,]|\(\?(?:R|[0-9]|&|P>)|"
            r"\([^)]*[*+][^)]*\)[*+]|\(\?[xV]|\{[ide]<", pattern):
        raise ValueError("unsafe or excessive regex")
    return regex.compile(pattern)


def _glob(value):
    # A named-capture selector is a full path regex, as in
    # (?P<app>\w+)/mutations/(?P<name>\w+)\.py. Ordinary * stops at /.
    if len(value) > 1024:
        raise ValueError("glob too long")
    if "(?P<" in value:
        return _compile(value)
    pieces = re.split(r"(\*\*/|\*\*|\*|\?|\[!?[\w-]+\])", value)
    tokens = {"**/": "(?:[^/]+/)*", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    return regex.compile("".join(
        tokens.get(p, p.replace("[!", "[^") if i % 2 else re.escape(p))
        for i, p in enumerate(pieces)))


class _Rule:
    def __init__(self, value):
        self.value = value
        self.pattern = _compile(value.regex) if value.regex else None
        # A leading ! supplies the exception list within the existing globs field.
        self.paths = [_glob(g) for g in value.globs if not g.startswith("!")]
        self.except_paths = [_glob(g[1:]) for g in value.globs if g.startswith("!")]

    def select(self, path):
        if any(p.fullmatch(path, timeout=.02) for p in self.except_paths):
            return None
        for pattern in self.paths:
            if m := pattern.fullmatch(path, timeout=.02):
                return m
        return None

    def targets(self, path):
        groups = self.select(path).groupdict()
        for template in self.value.also:
            def fill(m):
                if not groups.get(m[1]):
                    raise ValueError("unknown or empty capture in also")
                return groups[m[1]]
            target = re.sub(r"\{(\w+)\}", fill, template)
            if "{" in target or "}" in target or frozen.excluded(target):
                raise ValueError("invalid also target")
            yield target

    def check(self, line, timeout=.02):
        if not self.pattern:
            return True
        if len(line) > 16384:
            raise ValueError("line too long for regex")
        return bool(self.pattern.search(line, timeout=timeout))

    def lines(self, data, ranges=None):
        if not self.pattern:
            yield ranges[0][0] if ranges else 1
            return
        deadline = monotonic() + .1
        lines = data.decode().split("\n")
        if lines[-1] == "":
            lines.pop()
        for lo, hi in (ranges if ranges is not None else [(1, len(lines))]):
            for n in range(lo, min(hi, len(lines)) + 1):
                left = deadline - monotonic()
                if left <= 0:
                    raise TimeoutError("regex exceeded 100 ms per file")
                if self.check(lines[n-1].removesuffix("\r"), min(.02, left)):
                    yield n

    def example(self, rt, scope, files, sample, expected):
        if len(sample) >= 2 and sample[0] in "'\"" and sample[-1] == sample[0]:
            line = sample[1:-1]
            if self.value.also and expected:
                raise ValueError("also requires a path:line example")
        else:
            path, _, number = sample.rpartition(":")
            if not number.isdecimal() or path not in files or frozen.excluded(path):
                raise ValueError("expected an existing path:line or a quoted line")
            data = read(rt.root, path, scope.head if scope.mode == "committed" else None)
            lines = data.decode().splitlines()
            if frozen.reason(data) or not 1 <= int(number) <= len(lines):
                raise ValueError("invalid example location")
            if not self.select(path):
                if expected:
                    raise ValueError("example outside globs")
                return
            line = lines[int(number)-1]
            if expected:
                for target in self.targets(path):
                    if target not in files:
                        raise ValueError(f"unresolved also target {target}")
        if "\n" in line or self.check(line) != expected:
            raise ValueError("example did not match" if expected else "counter-example matched")
        return line


def _files(rt, scope):
    files = frozen.paths(rt, scope)
    for f in scope.files:
        if f.deleted or f.skipped:
            files.pop(f.path, None)
    return {p: entry for p, entry in files.items() if entry != () and not frozen.excluded(p)}


def _identity(data):
    return set(data.globs), data.regex, set(data.also), data.ask or data.say


def duplicate(rt, scope, learning, corrects):
    return next((i for i in rt.store.visible(scope, kind="learning")
                 if i.id != corrects and _identity(i.data) == _identity(learning)), None)


def registration(rt, scope, learning, corrects=""):
    """Validate examples, keeping working lessons’ locations instead of copying potentially sensitive lines."""
    errors, samples, hits = [], [], 0
    tried = 0
    quoted = learning
    if learning.aspect in ("query", "regex") and not learning.regex.strip():
        errors.append("supply a regex for the call shape")
    if learning.aspect and learning.aspect not in ASPECTS:
        errors.append("unknown aspect")
    if not all(s.strip() for s in (learning.say, learning.source, learning.example)):
        errors.append("say, source and example are required")
    if duplicate(rt, scope, learning, corrects):
        errors.append("duplicate learning")
    try:
        rule = _Rule(learning)
        files = _files(rt, scope)
        selected = {p: v for p, v in files.items() if rule.select(p)}
        if not selected:
            errors.append("globs match no files")
        for sample, expected in [(learning.example, True), (learning.counter_example, False)]:
            if sample:
                try:
                    line = rule.example(rt, scope, files, sample, expected)
                    if line is not None and not learning.working:
                        field = "example" if expected else "counter_example"
                        quoted = replace(quoted, **{field: f'"{line}"'})
                except _ERRORS as exc:
                    errors.append(str(exc) or "example unavailable")
        skipped = []
        for path, data in frozen.contents(rt, selected, skipped):
            if learning.also and not any(p in files for p in rule.targets(path)):
                continue
            if learning.regex and len(data) > 16384 and any(len(line) > 16384 for line in data.splitlines()):
                skipped.append(f"{path}: long line")
                continue
            tried += data.count(b"\n") + bool(data and not data.endswith(b"\n"))
            for n in rule.lines(data):
                hits += 1
                if len(samples) < 5:
                    samples.append(f"{path}:{n}")
        if selected and len(skipped) == len(selected):
            errors.append("no readable files matched")
        if learning.regex and hits >= 5 and hits * 4 > tried:
            errors.append(f"too broad ({hits} of {tried} lines), narrow the regex or globs")
        if skipped:
            samples.append(f"Files skipped: {len(skipped)} (unreadable, generated or over size limits)")
        if hits > _ALL_LIMIT and learning.scope == "all":
            errors.append("too many hits for all, use changed_lines or new_files")
    except _ERRORS as exc:
        errors.append(str(exc) or type(exc).__name__)
    return Validation(not errors, hits, tuple(samples), tuple(errors)), quoted


def match(rt, scope, learned: list[Item]) -> list[Match]:
    if not learned:
        return []
    files = _files(rt, scope)
    changed = {f.path for f in scope.files}
    matches = []
    for item in learned:
        value = item.data
        if not isinstance(value, Learning) or item.lifecycle in ("withdrawn", "retired"):
            continue
        try:
            rule = _Rule(value)
            if not any(rule.select(p) for p in files):
                matches.append(Match(item.id, (), lapsed=True))
                continue
            refs, missing = [], set()
            for f in scope.files:
                if f.skipped or frozen.excluded(f.path) or not rule.select(f.path):
                    continue
                if value.scope == "new_files" and not f.new:
                    continue
                targets = {p for p in rule.targets(f.path) if p in files} - changed
                if value.also and not targets:
                    continue
                if f.deleted and rule.pattern:
                    continue
                rev = scope.merge_base if f.deleted else scope.head if scope.mode == "committed" else None
                data = read(rt.root, f.path, rev)
                if frozen.reason(data):
                    continue
                checksum = sha256(data).hexdigest()
                if not f.deleted and checksum != f.sha256:
                    raise ValueError("snapshot changed")
                ranges = f.ranges if value.scope == "changed_lines" and not f.new else None
                for n in rule.lines(data, ranges):
                    refs.append(Ref(f.path, n, checksum))
                    missing.update(targets)
            if refs:
                matches.append(Match(item.id, tuple(refs), tuple(sorted(missing))))
        except _ERRORS as exc:
            raise ValueError("learning match incomplete") from exc
    return matches
