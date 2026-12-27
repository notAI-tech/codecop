"""Deployment files and their literal declarations. Only locations survive a word search."""
import re
from pathlib import Path

from . import facts, frozen
from .contracts import RunFile, RuntimeFiles
from .inventory import RUNTIME

LIMIT = 200
SKIP = re.compile(RUNTIME["skip"], re.I)
FILES = [(k, re.compile(v, re.I)) for k, v in RUNTIME["files"].items()]
COPIES = ("replicas", "minReplicas", "maxReplicas")
PORTS = ("containerPort", "targetPort", "EXPOSE")


def declarations(kind, path, lines):
    section, indent = "", None
    image_keys = ("image",)
    if kind == "Helm":
        file = Path(path)
        values = file.name.startswith("values") and "templates" not in file.parts
        image_keys = ("image", "repository") if values else ()
    stages = {}
    image = None
    for n, line in enumerate(lines, 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if kind == "Container":
            if re.match(r"FROM\s", text, re.I):
                image = None
                if m := re.fullmatch(r"FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+([\w.-]+))?", text, re.I):
                    base, alias = m.groups()
                    resolved = stages.get(base.lower(), base)
                    if resolved and re.fullmatch(r"[\w./:@-]+", resolved):
                        image = ("image", resolved, path, n)
                    if alias:
                        stages[alias.lower()] = image[1] if image else None
            elif re.match(r"EXPOSE\s", text, re.I):
                for port in text.split()[1:]:
                    if re.fullmatch(r"\d+(?:/\w+)?", port):
                        yield "EXPOSE", port.split("/")[0], path, n
            continue
        if not line[0].isspace():
            section, indent = text.partition(":")[0], None
        depth = len(line) - len(line.lstrip())
        if depth and section in ("services", "metadata"):
            indent = indent or depth
            if kind == "Compose" and section == "services" and depth == indent:
                if m := re.match(r"""["']?([\w.-]+)["']?:""", text):
                    yield "name", m[1], path, n
        m = re.fullmatch(r"""(?:-\s+)?(\w+):\s+["']?([^{}"'#]+?)["']?(?:\s+#.*)?""", text)
        if not m:
            continue
        key, value = m.groups()
        if key in COPIES + PORTS and value.isdecimal():
            yield key, value, path, n
        elif key == "schedule" and re.fullmatch(r"[\w*/?, @-]+", value):
            yield key, value, path, n
        elif re.fullmatch(r"[\w./:@-]+", value):
            if key in image_keys:
                yield "image", value, path, n
            elif kind == "Manifest" and key == "kind" and not depth:
                yield key, value, path, n
            elif key == "name" and ((kind == "Manifest" and section == "metadata" and depth == indent)
                                    or (Path(path).name == "Chart.yaml" and not depth)):
                yield key, value, path, n
    if image:
        yield image


def scan(rt, scope, repo_names):
    paths = {p: v for p, v in frozen.paths(rt, scope).items() if not SKIP.search(p)}
    charts = {Path(p).parent: p for p in paths if Path(p).name == "Chart.yaml"}
    groups = {p: [] for p in charts.values()}
    kinds = dict.fromkeys(groups, "Helm")
    for path in paths:
        file = Path(path)
        parent = next((d for d in file.parents if d in charts), None) if charts else None
        if parent is not None and (file.relative_to(parent).parts[0] == "templates" or
                                   re.fullmatch(r"values(?:[.-].*)?\.ya?ml", file.name)):
            groups[charts[parent]].append(path)
        elif path not in kinds and (kind := next((k for k, pattern in FILES if pattern.search(path)), None)):
            kinds[path] = kind
    candidates = set(kinds).union(*groups.values())
    files = {p: data.decode().splitlines() for p, data in frozen.contents(rt, {p: paths[p] for p in sorted(candidates)}, [])}
    entries, sources = [], {}
    for path, kind in sorted(kinds.items()):
        if path not in files:
            continue
        members = tuple(sorted(p for p in groups.get(path, ()) if p in files))
        parts = (path, *members)
        if kind == "Platform" and any(line.startswith("kind:") for line in files[path]):
            kind = "Manifest"
        fields = tuple(d for p in parts for d in declarations(kind, p, files[p])) if kind != "Process" else ()
        if kind == "Manifest":
            resource = next((v for k, v, *_ in fields if k == "kind"), None)
            if not resource:
                continue
            kind = "Kubernetes " + resource
        names = [v for k, v, *_ in fields if k == "name"]
        anchor = "image" if kind == "Container" else "name"
        line = next((n for k, _, p, n in fields if p == path and k == anchor), 1)
        entry = RunFile(kind, ", ".join(names) or Path(path).name, path, line, fields, members)
        entries.append(entry)
        sources.update({p: files[p] for p in parts})
    if len(entries) > LIMIT:
        entries.sort(key=lambda e: not matches(e.declarations, repo_names))
    return RuntimeFiles(tuple(entries[:LIMIT]), more=len(entries) > LIMIT), sources


def mention(files, word):
    boundary = r"[\w./-]" if word.startswith("/") else r"\w"
    token = re.compile(f"(?<!{boundary}){re.escape(word)}(?!{boundary})")
    return next(((repo, path, n) for (repo, path), lines in files.items()
                 for n, line in enumerate(lines, 1) if token.search(line)), None)


def matches(declarations, repo_names):
    for key, value, *_ in declarations:
        if key == "image":
            value = value.split("@")[0].split("/")[-1].split(":")[0]
        if key in ("name", "image") and value.lower() in repo_names:
            return True
    return False


def paired(repo, entry, folder, bases):
    if matches(entry["declarations"], {Path(repo).name.lower()}):
        return True
    cited = {ref for basis in bases for ref, *_ in facts.CITATION.findall(basis)}
    return any(f"{folder}/{p}" in cited for p in (entry["path"], *entry["members"]))


def summary(entry):
    details = []
    for key, value, *_ in entry["declarations"]:
        if key in PORTS:
            details.append("port " + value)
        elif key == "replicas":
            details.append("1 copy" if value == "1" else f"{value} copies")
        elif key in ("minReplicas", "maxReplicas", "image", "schedule"):
            details.append(f"{key} {value}")
    return ", ".join(dict.fromkeys(details))
