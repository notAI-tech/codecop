"""Coverage counts for database access through ORMs and query builders (JVM and Rust).

Every ORM extractor says, per library: calls seen, calls turned into at least one site, sites emitted, calls
not translated and why. Nothing is dropped silently: a call that cannot be translated is counted with a reason.
The inventory summary gets `orm_calls` (library -> calls seen in application code, the original summary shape),
`orm_calls_in_tests`, and `orm_coverage` (library -> the detail).
"""

from __future__ import annotations

from collections import Counter

# How many reasons are listed per library. A setting: `[discover] orm_top_reasons`.
DEFAULT_TOP_REASONS = 12
TOP_REASONS = DEFAULT_TOP_REASONS
# How many places are named per reason (file:line of a call that was not translated). A setting:
# `[discover] orm_reason_examples`.
DEFAULT_REASON_EXAMPLES = 3
REASON_EXAMPLES = DEFAULT_REASON_EXAMPLES


class Stats:
    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.test_calls: Counter[str] = Counter()
        self.translated: Counter[str] = Counter()
        self.test_translated: Counter[str] = Counter()
        self.sites: Counter[str] = Counter()
        self.reasons: dict[str, Counter[str]] = {}
        self.misses: list[dict] = []      # every call not translated: library, file, line, reason (for sampling)

    def clear(self) -> None:
        self.__init__()

    def seen(self, library: str, is_test: bool = False) -> None:
        (self.test_calls if is_test else self.calls)[library] += 1

    def hit(self, library: str, n_sites: int = 1, is_test: bool = False) -> None:
        if is_test:
            self.test_translated[library] += 1
        else:
            self.translated[library] += 1
            self.sites[library] += n_sites

    def miss(self, library: str, reason: str, file: str = "", line: int = 0, is_test: bool = False) -> None:
        if is_test:
            return
        self.reasons.setdefault(library, Counter())[reason] += 1
        self.misses.append({"library": library, "file": file, "line": line, "reason": reason})

    def summary(self) -> dict:
        if not self.calls and not self.test_calls:
            return {}
        coverage = {}
        for lib in sorted(self.calls):
            calls, done = self.calls[lib], self.translated[lib]
            reasons = self.reasons.get(lib, Counter())
            examples: dict[str, list[str]] = {}
            for m in self.misses:
                if m["library"] == lib and m["file"] and len(examples.setdefault(m["reason"], [])) < REASON_EXAMPLES:
                    examples[m["reason"]].append(f"{m['file']}:{m['line']}")
            top = dict(reasons.most_common())      # cut to the setting once, in finish()
            coverage[lib] = {
                "calls": calls, "translated": done, "sites": self.sites[lib],
                "not_translated": sum(reasons.values()),
                "share_translated": round(done / calls, 3) if calls else None,
                "translated_in_tests": self.test_translated[lib],
                "reasons": top,
                "examples": {r: examples.get(r, []) for r in top if examples.get(r)},
            }
        return {"orm_calls": dict(self.calls.most_common()), "orm_calls_in_tests": dict(self.test_calls.most_common()),
                "orm_coverage": coverage}


# ---- one shape for every translator ------------------------------------------------------------------------
# Whether ORM and builder calls in test files become sites: `[discover] orm_in_tests` (the old Python name
# `orm_tests` is still read). Off by default: a test's statements are never ranked, and in some repositories
# there are as many of them as application ones. Strings of SQL in tests are reported either way, with `is_test`.
IN_TESTS = False
# Counts with a "<library>-<kind>" name are kinds of one library (jpa-lazy, jpa-criteria, jdbi-stringtemplate).
_KINDS = ("jpa", "jdbi", "spring-data")


def apply_settings(settings: dict | None) -> None:
    global IN_TESTS, TOP_REASONS, REASON_EXAMPLES
    settings = settings or {}
    IN_TESTS = bool(settings.get("orm_in_tests", settings.get("orm_tests", False)))
    TOP_REASONS = int(settings.get("orm_top_reasons", DEFAULT_TOP_REASONS))
    REASON_EXAMPLES = int(settings.get("orm_reason_examples", DEFAULT_REASON_EXAMPLES))


def _row(language: str) -> dict:
    return {"language": language, "calls_seen": 0, "translated": 0, "sites": 0, "not_translated": 0, "reasons": [],
            "in_tests": {"seen": 0, "translated": 0, "skipped": 0}, "raw_passthrough": 0}


def _reasons(counts: dict | None, examples: dict | None = None) -> list[dict]:
    """[{reason, count, example}], most frequent first; `example` is one file:line or ""."""
    out = []
    for reason, n in sorted((counts or {}).items(), key=lambda kv: (-kv[1], kv[0])):
        ex = (examples or {}).get(reason) or ""
        out.append({"reason": reason, "count": n, "example": ex[0] if isinstance(ex, list) else ex})
    return out


def _raw_passthrough(reasons: list[dict]) -> int:
    return sum(r["count"] for r in reasons if "raw sql" in r["reason"].lower())


def _tests(seen: int | None, translated: int | None) -> dict:
    """Calls in test code: all skipped unless `orm_in_tests`. `seen` is None when test files were not read."""
    if IN_TESTS:
        return {"seen": seen, "translated": translated, "skipped": 0}
    return {"seen": seen, "translated": 0, "skipped": seen}


def _add(a, b):
    return None if a is None or b is None else a + b


def _fold(into: dict, row: dict, kind: str) -> None:
    """Add a kind's counts (jpa-lazy) to its library's row, keeping the kind's own figures under `kinds`."""
    for key in ("calls_seen", "translated", "sites", "not_translated", "raw_passthrough"):
        into[key] += row[key]
    for key in ("seen", "translated", "skipped"):
        into["in_tests"][key] = _add(into["in_tests"][key], row["in_tests"][key])
    merged = {r["reason"]: dict(r) for r in into["reasons"]}
    for r in row["reasons"]:
        if r["reason"] in merged:
            merged[r["reason"]]["count"] += r["count"]
        else:
            merged[r["reason"]] = dict(r)
    into["reasons"] = sorted(merged.values(), key=lambda r: (-r["count"], r["reason"]))
    into.setdefault("kinds", {})[kind] = {k: row[k] for k in ("calls_seen", "translated", "sites", "not_translated")}


def unify(language: str, extras: dict, go_untranslated: list | None = None) -> dict:
    """One extractor's ORM counts as `{library: row}` in the one documented shape, taking the extractor's own
    keys (`orm`, `orm_calls`, `orm_calls_in_tests`, `orm_coverage`, `orm_go`) out of `extras`.

    row = {language, calls_seen, translated, sites, not_translated, reasons[{reason, count, example}],
           in_tests{seen, translated, skipped}, raw_passthrough, kinds?, details?}. Counts are calls in
    application code except `sites` (statements emitted) and `in_tests` (calls in test code)."""
    calls = extras.pop("orm_calls", None) or {}
    in_tests = extras.pop("orm_calls_in_tests", None) or {}
    detail = extras.pop("orm", None) or {}
    coverage = extras.pop("orm_coverage", None) or {}
    go = extras.pop("orm_go", None)
    rows: dict[str, dict] = {}
    for lib, c in calls.items():
        if isinstance(c, dict):                       # Python: the library's whole account under orm_calls
            row = rows[lib] = _row(language)
            row.update(calls_seen=c.get("calls_seen", 0), translated=c.get("calls_translated", 0), sites=c.get("sites_emitted", 0),
                       not_translated=c.get("calls_not_translated", 0),
                       reasons=_reasons(c.get("not_translated_reasons"), c.get("not_translated_examples")))
            row["raw_passthrough"] = _raw_passthrough(row["reasons"])
            # test files are read only with orm_in_tests, so calls in them are not counted when it is off
            row["in_tests"] = {"seen": None, "translated": None if IN_TESTS else 0, "skipped": 0 if IN_TESTS else None,
                               "files_skipped": c.get("test_files_not_read", 0)}
            row["details"] = {k: v for k, v in c.items() if k not in (
                "calls_seen", "calls_translated", "sites_emitted", "calls_not_translated", "not_translated_reasons",
                "not_translated_examples", "share_translated")}
    for lib, d in detail.items():
        row = rows[lib] = _row(language)
        if "app" in d or "in_tests" in d:             # TypeScript: {app, in_tests}
            app, tst = d.get("app") or {}, d.get("in_tests") or {}
            row.update(calls_seen=app.get("calls_seen", 0), translated=app.get("calls_translated", 0), sites=app.get("sites", 0),
                       not_translated=app.get("calls_not_translated", 0), reasons=_reasons(app.get("not_translated_reasons"), app.get("examples")))
            row["in_tests"] = _tests(tst.get("calls_seen", 0), tst.get("calls_translated", 0))
            row["raw_passthrough"] = _raw_passthrough(row["reasons"])
        else:                                         # Go: flat per library
            examples: dict[str, str] = {}
            for u in go_untranslated or ():
                if u[0] == lib:
                    examples.setdefault(u[3], f"{u[1]}:{u[2]}")
            row.update(calls_seen=d.get("calls_seen", 0), translated=d.get("calls_translated", 0), sites=d.get("sites_emitted", 0),
                       not_translated=d.get("calls_not_translated", 0), reasons=_reasons(d.get("reasons"), examples),
                       raw_passthrough=d.get("raw_sql_calls", 0))
            seen = d.get("calls_seen_in_tests", 0)
            row["in_tests"] = _tests(seen, None)      # the Go pass counts test calls and translates them only with the setting
    for lib, c in coverage.items():                   # Java and Rust
        row = rows[lib] = _row(language)
        row.update(calls_seen=c.get("calls", 0), translated=c.get("translated", 0), sites=c.get("sites", 0),
                   not_translated=c.get("not_translated", 0),
                   reasons=_reasons(c.get("reasons"), c.get("examples")))
        row["raw_passthrough"] = _raw_passthrough(row["reasons"])
        row["in_tests"] = _tests(in_tests.get(lib, 0), c.get("translated_in_tests"))
    for lib, n in calls.items():                      # counted by a pattern, no translator: every call is untranslated
        if lib not in rows and isinstance(n, int) and not isinstance(n, bool):
            row = rows[lib] = _row(language)
            row.update(calls_seen=n, not_translated=n,
                       reasons=[{"reason": "library not translated: its calls are counted only", "count": n, "example": ""}] if n else [])
            row["in_tests"] = _tests(in_tests.get(lib, 0), 0)
    for lib, n in in_tests.items():                   # seen in test code only
        if lib not in rows and isinstance(n, int):
            rows[lib] = _row(language)
            rows[lib]["in_tests"] = _tests(n, None)
    for lib in sorted(rows):                          # jpa-lazy, jpa-criteria ... are kinds of jpa
        base = next((b for b in _KINDS if lib.startswith(b + "-")), "")
        if base:
            _fold(rows.setdefault(base, _row(language)), rows.pop(lib), lib[len(base) + 1:])
    if go:
        extras.setdefault("_orm_details", {})["go"] = go
    return rows


def finish(libraries: dict, details: dict, dropped: dict) -> dict:
    """`summary.orm` and the flat `summary.orm_calls`. `dropped`: what the one-site-per-call rule removed."""
    for lib, n in (dropped.get("test_sites_skipped") or {}).items():
        row = libraries.get(lib)
        if row is not None:
            row["in_tests"]["sites_skipped"] = n
    for row in libraries.values():
        row["reasons_total"] = len(row["reasons"])
        row["reasons"] = row["reasons"][:TOP_REASONS]
    keys = ("calls_seen", "translated", "sites", "not_translated", "raw_passthrough")
    totals = {k: sum(r[k] for r in libraries.values()) for k in keys}
    totals["libraries"] = len(libraries)
    for k in ("seen", "translated", "skipped"):
        vals = [r["in_tests"][k] for r in libraries.values()]
        totals["in_tests_" + k] = sum(v for v in vals if v is not None)
    totals["raw_sites_replaced"] = dropped.get("raw_sites_replaced", 0)          # an unresolved raw site at a call a translator wrote out
    totals["orm_sites_dropped_for_literal_sql"] = dropped.get("orm_sites_dropped", 0)
    totals["nested_calls_merged"] = dropped.get("nested_calls_merged", 0)       # execute(text("...")): the call that runs it is the site
    orm = {"libraries": libraries, "totals": totals, "in_tests": IN_TESTS}
    if details:
        orm["details"] = details
    return {"orm": orm, "orm_calls": {lib: r["calls_seen"] for lib, r in sorted(libraries.items(), key=lambda kv: -kv[1]["calls_seen"])}}


def one_site_per_call(raw: list, ghosts: dict | None = None) -> tuple[list, dict]:
    """One call, one site, in every language. Where a raw-string extractor and a translator both report the
    same call (same file, line and enclosing function):
    - the translator's site wins when it produced SQL and the raw site has none (`session.execute(select(...))`
      seen as "SQL in a variable" and as a SELECT);
    - the raw site wins when its string is literal SQL (the translator saw the call's shape, the string is the
      statement that runs);
    - `execute(text("SELECT ..."))`: the call that runs the string is the site, the wrapper inside it is not.
    Also the test-code rule: a site a translator synthesised from a call in test code is dropped unless
    `orm_in_tests`; a site that was a string first (JPQL in an annotation) stays, as raw strings in tests do.

    With `ghosts` (a dict), a site that lost to another stays in the returned list and is entered there as
    id(site) -> the site that replaced it: discover gives it the id it always had, hands that id to its
    replacement as `previous_ids`, and does not emit it. Without, the losers are left out.
    Returns (sites, {raw_sites_replaced, orm_sites_dropped, nested_calls_merged, test_sites_skipped{library: n}})."""
    skipped: Counter[str] = Counter()
    if not IN_TESTS:
        kept = []
        for r in raw:
            if r.is_test and r.resolution == "orm" and r.orm and not r.orm.get("id_from") and not r.orm.get("source"):
                skipped[r.orm.get("library", "")] += 1
            else:
                kept.append(r)
        raw = kept
    by_place: dict[tuple, list] = {}
    for r in raw:
        if r.kind == "call":
            by_place.setdefault((r.file, r.line, r.symbol), []).append(r)
    lost: dict[int, object] = {}         # id(site that lost) -> the site that stands for the call
    replaced = dropped = nested = 0
    for group in by_place.values():
        if len(group) < 2:
            continue
        strings = [r for r in group if r.sql and not r.orm]
        for outer in strings:
            for inner in strings:
                if (inner is not outer and id(outer) not in lost and id(inner) not in lost and inner.sql == outer.sql
                        and inner.sink != outer.sink and inner.sink and inner.sink.rsplit(".", 1)[-1] + "(" in outer.expr):
                    lost[id(inner)] = outer
                    nested += 1
        made = [r for r in group if r.resolution == "orm" and r.sql and not (r.orm or {}).get("id_from")]
        plain = [r for r in group if r.resolution != "orm" and not r.orm and id(r) not in lost]
        if not made or not plain:
            continue
        literal = [r for r in plain if r.sql and r.resolution in ("literal", "constant", "template", "file")]
        for r in made:
            winner = next((x for x in literal if x.end_line == r.end_line), None)
            if winner is not None:
                lost[id(r)] = winner
                dropped += 1
        standing = [r for r in made if id(r) not in lost]
        if standing:
            for r in plain:
                if r.sql is None:
                    lost[id(r)] = standing[0]
                    replaced += 1
    counts = {"raw_sites_replaced": replaced, "orm_sites_dropped": dropped, "nested_calls_merged": nested,
              "test_sites_skipped": dict(skipped)}
    if ghosts is not None:
        ghosts.update(lost)
        return raw, counts
    return [r for r in raw if id(r) not in lost], counts


def merge_extras(into: dict, more: dict) -> None:
    """Add one extractor's summary counts to the inventory's: per-library dictionaries are merged, so a
    repository in two languages keeps both languages' libraries."""
    for key, value in more.items():
        cur = into.get(key)
        if isinstance(cur, dict) and isinstance(value, dict) and (key == "orm" or key.startswith("orm_") or key == "named_queries"):
            for k, v in value.items():
                if isinstance(cur.get(k), int) and isinstance(v, int):
                    cur[k] += v
                else:
                    cur[k] = v
        else:
            into[key] = value
