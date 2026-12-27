"""Check runtime citations without retaining the supplied file."""
import re
from pathlib import Path

from . import repos, scope


CITATION = re.compile(r"(?<![\w./-])([\w./-]+):([1-9]\d{0,8})(?:-(\d{1,9}))?\b")  # path:line or path:first-last


def paths(fact):
    return {path.removeprefix("./") for path, *_ in CITATION.findall(f"{fact.subject} {fact.basis}")}


def expectation(item):
    f = item.data
    return f"Expectation — {mark(item.id, vars(f), {})} · {f.subject}: {f.value} ({f.basis})"


def literal(rt, fact):
    roots = {Path(p).name: Path(p) for p in repos.linked(rt.store.project)[0]}
    cited = set()
    for path, n, last in CITATION.findall(fact.basis):
        prefix, _, rest = path.partition("/")
        try:
            lines = scope.read(roots.get(prefix, rt.root), rest if prefix in roots else path).decode().splitlines()
            cited.update(re.findall(r"\w+", " ".join(lines[int(n)-1:max(int(n), int(last or n))][:40])))
        except (OSError, ValueError):
            continue
    numbers = {t for t in re.findall(r"\w+", fact.value) if t[0].isdigit()}
    return bool(numbers) and numbers <= cited


def refresh(rt, items):
    # A published fact is immutable. Carry only changed marks with the repository list.
    return tuple(sorted((i.id, now) for i in items if not i.data.supplied
                        and (now := literal(rt, i.data)) != bool(i.data.verified)))


def mark(key, data, checks):
    return "Verified" if checks.get(key, data.get("verified")) else "Estimated"
