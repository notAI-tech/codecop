"""Find places to verify in the changed parts of pinned source files."""
import json
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from . import evidence, frozen, learning
from .contracts import Inventory, Item, Ref, Site


def _load():
    groups = defaultdict(list)
    data = json.loads(Path(__file__).with_name("patterns.json").read_text(encoding="utf8"))
    runtime = data.pop("runtime")
    screen_files = re.compile(data.pop("screen_files"), re.I)
    for aspect, rules in data.items():
        for extensions, patterns in rules.items():
            for pattern in patterns:
                if aspect in ("query", "regex"):
                    pattern = re.sub(r"(?<!\\)\\\.(?!\\s)", lambda _: r"\.\s*", pattern)
                compiled = re.compile(pattern, re.M)
                for ext in extensions.split():
                    groups[ext].append((aspect, compiled))
    return groups, runtime, screen_files


_RULES, RUNTIME, SCREEN_FILES = _load()
_IGNORE = re.compile(
    r"(?i)(?:^|/)(?:tests?|__tests__|specs?|fixtures|testdata|generated|__generated__|vendor|third_party|node_modules)/"
    r"|(?:^|/)(?:test_|spec_)|[._-](?:tests?|spec|generated|g|designer|gen|pb)\."
    r"|(?:^|/)tests?\.\w+$"
    r"|(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|composer\.lock|Cargo\.lock|go\.sum)$"
    r"|\.lock(?:b)?$|(?-i:Tests?\.(?:java|kt|php|cs)$)"
)


_PARENS = re.compile(r"[()]")
_SQL_END = re.compile(r"""[;`]|"{3}|'''|["']\s*[,)]?\s*$""", re.M)


# Keep the changed-line check broad. The project's list needs literal names: no dynamic lookups, no method names.
# A name read from the environment or a flag call always counts; one read from a settings or config object counts
# only when written in capitals (settings.DEBUG), since any other field of such an object is ordinary data.
_SETTINGS = [pattern for aspect, pattern in _RULES["*"] if aspect == "setting"]
_KEY = re.compile(r"""\s*(?:\w+\s*\(\s*)?["'`]([\w.:-]+)["'`]""")
_MEMBER = re.compile(r"([A-Za-z_]\w*)")
_DEFAULT = re.compile(r"""\s*(?:,\s*(?:default\s*=\s*)?|(?:\|\||\?\?|or\b)\s*)"""
                      r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`|[+-]?[\w.]+|\[\]|\{\})"""
                      r"""(?=\s*(?:$|[,;)\]}#]|//))""")
_FLAG = re.compile(r"(?i)(?:^|[_.-])(?:enable[ds]?|disable[ds]?|feature|flag)(?:$|[_.-])")


_SENSITIVE = re.compile("PASSWORD|SECRET|TOKEN|KEY|CREDENTIAL", re.I)
_USERINFO = re.compile(r"://[^\s/@]*:[^\s/@]*@")  # user:password@, either part may be empty


def settings(line, hidden=None, defaults=None):
    """Static reads on one line. Never evaluate a default or consult the environment.
    Append each suppressed default to hidden before yielding its read, for comparison and omitting source quotes.
    """
    if line.lstrip().startswith(("#", "//", "/*", "*")):
        return
    for pattern in _SETTINGS:
        for hit in pattern.finditer(line):
            prefix = hit[0].lower()
            if hit.start() and line[hit.start() - 1] in "'\"`":
                continue
            key = _KEY.match(line, hit.end())
            call = key and "(" in line[hit.start():key.end()]
            if not key and prefix.endswith("."):
                key = _MEMBER.match(line, hit.end())
            if not key:
                continue
            name = key[1]
            rest = line[key.end():].lstrip()
            if not call and prefix.endswith("."):
                if rest.startswith("(") or prefix == "env." and not name.isupper():
                    continue
            if prefix.startswith(("settings", "config")) and not name.isupper():
                continue
            argument = call and rest.startswith(",")
            if (call or prefix.endswith("[")) and not argument:
                if not rest.startswith(")" if call else "]"):
                    continue
                rest = rest[1:].lstrip()
            if re.match(r"\+?=(?!=)", rest):
                continue
            if defaults is not None and (argument or rest.startswith(("||", "??")) or re.match(r"or\b", rest)):
                defaults.add(name)
            default = _DEFAULT.match(rest) if argument or not rest.startswith(",") else None
            value = default[1] if default else ""
            if value and (_SENSITIVE.search(name) or _USERINFO.search(value) or evidence.mask(f"{name}={value}")[1]):
                if hidden is not None:
                    hidden.append(value)
                value = ""
            yield name, value, prefix.startswith(("featureflag", "isenabled")) or bool(_FLAG.search(name))


def _hits(text, ext, file):
    starts = [0, *(m.end() for m in re.finditer("\n", text))]
    ranges = file.ranges
    ends = [b for _, b in ranges]
    hits = defaultdict(set)
    for aspect, pattern in (*_RULES["*"], *_RULES.get(ext, ())):
        for match in pattern.finditer(text):
            lo = bisect_right(starts, match.start())
            hi = bisect_right(starts, match.end() - 1)
            limit = min(len(text), match.end() + 4096)
            if aspect == "query" and (aspect, pattern) in _RULES["*"]:
                if end := _SQL_END.search(text, match.end(), limit):
                    hi = bisect_right(starts, end.start())
            elif aspect in ("query", "regex") and match[0].endswith("("):
                # Include edits inside multiline arguments, stopping at the closing paren.
                depth = 1
                for paren in _PARENS.finditer(text, match.end(), limit):
                    depth += 1 if paren[0] == "(" else -1
                    if depth == 0:
                        hi = bisect_right(starts, paren.start())
                        break
            if not file.new:
                i = bisect_right(ends, lo - 1)
                if i == len(ranges) or ranges[i][0] > hi:
                    continue
                while i < len(ranges) and ranges[i][0] <= hi:
                    changed = max(lo, ranges[i][0])
                    hits[aspect].add((changed, changed))
                    i += 1
            hits[aspect].add((lo, hi))
    for aspect, spans in hits.items():
        group = set()
        last = 0
        for lo, hi in sorted(spans):
            if group and lo > last:
                yield aspect, sorted(group)
                group.clear()
            group.update((lo, hi))
            last = max(last, hi)
        yield aspect, sorted(group)


def _site(aspect, refs, sources, fingerprint):
    if aspect == "regex":
        aspect = "validation or parsing"
        sources += ("regex",)
    return Site(aspect, refs[0].path, refs, sources, fingerprint)


def inventory(rt, scope, learned: list[Item], matches=None) -> Inventory:
    skipped, files, sites = set(), {}, []
    for f in scope.files:
        why = f.skipped or frozen.excluded(f.path)
        if f.deleted:
            why = "deleted, no current source"
        elif not why and _IGNORE.search(f.path):
            why = "test, generated or lock file"
        if why:
            skipped.add(f"{f.path}: {why}")
        else:
            files[f.path] = f

    errors, hashes = [], {}
    entries = frozen.paths(rt, scope, files)
    for path, data in frozen.contents(rt, entries, errors):
        f = files[path]
        if sha256(data).hexdigest() != f.sha256:
            skipped.add(f"{path}: changed since snapshot")
            continue
        ext = Path(path).suffix.lower().lstrip(".")
        if not any(a == "query" for a, _ in _RULES.get(ext, ())):
            skipped.add(f"no query patterns for .{ext} files" if ext else f"{path}: no extension")
        text = data.decode()
        lines = text.split("\n")
        for aspect, numbers in _hits(text, ext, f):
            refs = tuple(Ref(path, n, f.sha256) for n in numbers)
            content = "\n".join(lines[numbers[0]-1:numbers[-1]]).strip()
            fingerprint = sha256(content.encode()).hexdigest()
            sites.append(_site(aspect, refs, ("finder", "changed"), fingerprint))
            if len(numbers) == 1:
                hashes[refs[0]] = fingerprint

    # A security lesson is asked through its L line and handed to the security look; it lists no place of its own.
    places = {i.id: i.data.aspect for i in learned if i.kind == "learning" and i.data.aspect not in ("", "security")}
    if matches is None:
        matches = learning.match(rt, scope, learned)
    for hit in matches:
        if hit.learning_id not in places:
            continue
        for ref in hit.refs:
            if ref.path in files:
                sites.append(_site(places[hit.learning_id], (ref,), ("learned", hit.learning_id),
                                   hashes.get(ref)))

    operations = rt.store.operation_ids(s.operation for s in sites)
    merged = {}
    for site in sites:
        site = replace(site, operation=operations[site.operation])
        if prior := merged.get(site.id):
            site = replace(site, sources=tuple(dict.fromkeys(prior.sources + site.sources)))
        merged[site.id] = site
    ordered = sorted(merged.values(), key=lambda s: (s.operation, s.refs[0].path, s.refs[0].line, s.aspect))
    return Inventory(tuple(ordered), tuple(sorted(skipped.union(errors))))
