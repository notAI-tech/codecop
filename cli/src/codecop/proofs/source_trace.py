"""Join element dependencies, endpoint bindings and server paths at cited locations.

Keep each possible endpoint separate. An unchanged widget is affected only if a cited
line changed. No dependency on a prior scan or on a model-generated architecture map.
"""
from __future__ import annotations

from functools import lru_cache
import re

from ..kinds.ui.inventory import skip_reason
from . import change, ui_cache


def step(kind, label, file, line, confidence="linked"):
    return dict(kind=kind, label=label, file=file, line=line, confidence=confidence)


def consumers(root, extract, skipped):
    """Prefilter with Git, including non-ignored untracked JSX in a working tree."""
    try:
        paths = ui_cache.search(root, ["-lzE", "--all-match",
                                "-e", "<[[:alnum:]_.]*(Metric|StatCard|Kpi|KPI|Chart|Bars|Sparkline|Table|DataGrid|table)",
                                "-e", r"use[A-Z][[:alnum:]_]*\(|fetch\(|axios\.get\("],
                                ["*.tsx", "*.jsx"])
    except (OSError, change.ChangeError):
        skipped.append("Reverse dependency search")
        return
    for file in sorted(paths):
        if not file or skip_reason(file):
            continue
        path = root / file
        try:
            if not path.is_relative_to(root) or path.resolve() != path:
                skipped.append(file)
                continue
            for row, _ in extract(file, path.read_text(errors="replace")).values():
                if row["routes"]:
                    yield row
        except (OSError, RecursionError, ValueError, change.ChangeError):
            skipped.append(file)


def _stop(steps, fields):
    kinds = {s["kind"] for s in steps}
    if "handler" not in kinds:
        return "No handler resolved for this endpoint."
    if "query" not in kinds:
        return "No database query linked to this field."
    if any(s["kind"] == "query" and s["confidence"] == "inferred" for s in steps):
        return "Partial trace. Other inputs or filters may contribute to this result."
    if "table" not in kinds:
        return "The query’s source table is unresolved."
    if "column" not in kinds:
        return "No individual input columns resolved."
    # A table may mix direct fields and derived values. Matching one column does
    # not establish the origin of the other cells.
    columns = {s["label"].split()[0] for s in steps if s["kind"] == "column"}
    traced = set()
    for s in steps:
        if s["kind"] == "calculation":
            key, _, expr = s["label"].partition(" ← ")
            if (columns | traced).intersection(re.findall(r"\w+", expr)):
                traced.add(key)
    missing = [f for f in fields if re.sub(r"(?<!^)([A-Z])", r"_\1", f.split(".")[-1]).lower() not in traced]
    if missing:
        return "SQL source unresolved for " + ", ".join(missing) + "."
    return ""


def sql_counts(widgets):
    """Count elements, never paths. One widget may have several driver or conditional variants."""
    reached = partial = 0
    for row in widgets:
        paths = row.get("lineage") or []
        if any(any(step["kind"] == "query" for step in path["steps"]) for path in paths):
            reached += 1
            partial += any(path["stop"] for path in paths)
    return reached, partial


def attach(root, ch, rows, skipped, extract):
    next_app = any((root / folder).is_dir() for folder in ("app/api", "src/app/api"))
    suffixes = (".rs", ".sql", ".ts") if next_app else (".rs", ".sql")
    changes = {f["path"]: f for f in ch["files"] if f["path"].endswith(suffixes)}
    active = [r for r in rows if r["status"] != "removed"]
    if not changes and not any(r["routes"] for r in active):
        return
    from . import backend_trace, route_trace

    # Route and backend parsers read the working tree. Never mix it with an explicit
    # revision when there are uncommitted dependencies at different line numbers.
    explicit = ch.get("head") and ch["head"] == ch["commit"]
    backend_files = ["*" + suffix for suffix in suffixes]
    if next_app:
        backend_files.append("tsconfig.json")
    if explicit and change.git(root, "status", "--porcelain", "--", *backend_files).strip():
        skipped.append("Backend trace – checkout differs from the requested commit")
        return
    seen = {r["id"] for r in rows}
    if changes and explicit and change.git(root, "status", "--porcelain", "--", "*.tsx", "*.jsx", "*.ts").strip():
        skipped.append("Reverse trace – frontend differs from the requested commit")
    elif changes:
        for row in ui_cache.consumer_rows(root, extract, skipped, consumers):
            if row["id"] not in seen:
                active.append(dict(row, status="affected"))
    routes = sorted({url for r in active for url in r["routes"]})
    if not routes:
        return
    bindings = route_trace.resolve(root, routes)

    @lru_cache(None)
    def backend(file, line, fields, options, collection, branches):
        return backend_trace.trace(root, file, line, list(fields), options=options,
                                   collection=collection, branches=branches)

    @lru_cache(None)
    def sources():
        from ..kinds.ui.inventory import Source
        return Source(root)

    @lru_cache(None)
    def next_paths(url, fields):
        from . import next_trace
        return next_trace.trace(sources(), url, fields)

    def alternatives(row, url, client):
        binding = bindings.get(url, [])
        fields = tuple(row["fields"])
        if not binding and next_app and url.startswith("/api/") and any(s.get("_method") == "GET" for s in client):
            try:
                return next_paths(url, fields) or [[]]
            except (OSError, ValueError, RecursionError, change.ChangeError):
                skipped.append("Next.js route trace")
                return [[]]
        if not binding or binding[-1]["kind"] != "handler" or not fields:
            return [binding]
        h = binding[-1]
        collection = client[0].get("_collection") if client else None
        choices = [s["_branches"] for s in client if "_branches" in s]
        branches = tuple(choices[0]) if len(choices) == 1 else ()
        server = backend(h["file"], h["line"], fields, tuple(row["options"]), collection, branches)
        return [binding + [s for s in server if s["kind"] != "handler" or
                           (s["file"], s["line"]) != (h["file"], h["line"])]]

    with backend_trace.scope():
        for row in active:
            paths = []
            for url in row["routes"]:
                client = row.get("client", {}).get(url, [])
                for branch in alternatives(row, url, client):
                    cited = []
                    for s in [*client, *branch]:
                        f = changes.get(s["file"])
                        changed = bool(f and change.touched(f, s["line"], s["line"]))
                        public = {k: s[k] for k in ("kind", "label", "file", "line", "confidence")}
                        cited.append({**public, "changed": changed})
                    paths.append(dict(route=url, steps=cited, stop=_stop(cited, row["fields"])))
            if row["status"] == "affected":
                if not any(s["changed"] for path in paths for s in path["steps"]):
                    continue
                rows.append(row)
            if paths:
                row["lineage"] = paths
