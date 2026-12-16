"""Engines CodeCop can rank, profile, benchmark and report on.

Everything after discover goes through one `Engine` per database: which prompts
the agent gets, which variant kinds and cause codes it may return, how the
sandbox is started, how a table's access paths are described, and what the
report says about the limits of the run. Adding an engine is one subclass here
plus its adapter module; rank.py, profile.py, bench.py and report.py do not
name an engine.

    engines.get("postgres").sandbox("17")      # a context manager, see base.py for its methods
"""

from __future__ import annotations

import copy
import re

from .base import Measurement, QueryError, SandboxError, find_runtime, image_ready, list_sandboxes  # noqa: F401
from ..sqlinfo import CH_FINAL

# Cause codes every engine shares. Each engine adds its own.
COMMON_CAUSES = ("wide_read", "heavy_columns", "per_row_function", "full_sort", "offset_paging", "leading_wildcard", "in_loop",
                 "unbounded_result", "repeated_read", "join_order", "no_partition_pruning", "cross_tenant_scan", "other")


class Engine:
    name = ""
    label = ""
    rank_prompt = "rank"
    profile_prompt = "profile"
    variant_kinds: tuple[str, ...] = ()
    cause_codes: tuple[str, ...] = ()
    delivery: dict[str, str] = {}             # variant kind -> how the fix is delivered
    limits: tuple[str, ...] = ()
    evidence = ""                             # one line: what the numbers are
    # The sandbox image and the versions the sandbox's own SQL works on. `min_version` is the oldest server every
    # statement CodeCop sends is valid on (each engine says which features set it); `tested_version` is the newest one
    # the test suite has run against. A repository may target anything: `resolve_version` picks what is benchmarked.
    image = ""
    default_version = ""
    min_version: tuple[int, ...] = ()
    tested_version: tuple[int, ...] = ()
    min_reason = ""
    in_process = False        # True: the sandbox runs in this process (no container runtime, no image)
    auto = True               # `codecop scan --engine auto` runs it when it has sites

    def sandbox(self, version: str, runtime: str | None = None):
        raise NotImplementedError

    def image_for(self, version: str) -> str:
        return f"{self.image}:{version}" if self.image else ""

    @property
    def doctor_image(self) -> str:
        """The image `codecop doctor` checks: the one a scan uses when the repository names no version."""
        return self.image_for(self.default_version)

    def supported_text(self) -> str:
        if not self.min_version:
            return "no sandbox"
        return (f"{'.'.join(map(str, self.min_version))} and newer, tested up to {'.'.join(map(str, self.tested_version))}; "
                f"default {self.default_version}")

    def resolve_version(self, requested: str | None, source: str = "") -> dict:
        """Which server version the sandbox runs for a repository that targets `requested`.

        Never raises: an older, unreadable or missing version gets the nearest supported one and a note that says so.
        Returns {engine, requested, source, version, image, changed, reason, note}. `reason` is "" (the requested
        version is used), `older` (below what the sandbox's SQL needs), `unreadable` (no version number in it),
        `none` (nothing was requested) or `newer` (used as asked, but newer than CodeCop was tested with).
        `note` is the sentence the console output, bench.json and the report repeat."""
        asked = (requested or "").strip()
        numbers = version_numbers(asked)
        low = ".".join(map(str, self.min_version))
        out = {"engine": self.name, "requested": asked, "source": source, "version": asked, "image": "", "changed": False,
               "reason": "", "note": ""}
        if not self.min_version:
            return out
        if not asked:
            out.update(version=self.default_version, changed=True, reason="none",
                       note=f"no {self.label} version is known for this repository; benchmarked on {self.default_version} (CodeCop's default)")
        elif not numbers:
            out.update(version=self.default_version, changed=True, reason="unreadable",
                       note=f"repository targets {self.label} '{asked}', which names no version number; benchmarked on "
                            f"{self.default_version} (CodeCop's default)")
        elif numbers[:len(self.min_version)] < self.min_version:
            out.update(version=low, changed=True, reason="older",
                       note=f"repository targets {self.label} {asked}; benchmarked on {low}, the oldest version the sandbox "
                            f"supports ({self.min_reason}). Plans and available features can differ between the two")
        elif numbers[:len(self.tested_version)] > self.tested_version:
            out.update(reason="newer", note=f"{self.label} {asked} is newer than the newest version CodeCop was tested with "
                                            f"({'.'.join(map(str, self.tested_version))})")
        out["image"] = self.image_for(out["version"])
        return out

    def fallback_version(self, resolved: dict, why: str) -> dict:
        """The same record moved to the default version, for when the image of the chosen one can not be had."""
        if not self.min_version or resolved["version"] == self.default_version:
            return resolved
        was = resolved["version"]
        return {**resolved, "version": self.default_version, "image": self.image_for(self.default_version), "changed": True,
                "reason": "no_image",
                "note": (f"repository targets {self.label} {resolved['requested']}; " if resolved["requested"] else "")
                + f"the sandbox image for {was} is not available ({why}); benchmarked on {self.default_version} (CodeCop's default)"}

    def table_access(self, create_sql: str, name: str, baseline_sql: str, rows_estimate: int | None = None) -> dict:
        raise NotImplementedError

    def variant_extras(self, variant: dict) -> dict:
        """Fields derived from a variant's setup for the report to draw (the new key, the new index)."""
        return {"new_order_by": []}

    def skip_reason(self, sql: str) -> str:
        """Why SQL labelled with this engine cannot be a candidate on it, as a coverage reason, or "".

        other_engine: plainly written for another database, whatever the call site's label says.
        not_a_read: a read the benchmark does not run (a locking read). no_table: only catalog tables."""
        return ""

    def foreign_sql(self, sql: str) -> bool:
        return bool(self.skip_reason(sql))

    def site_skip_reason(self, site: dict) -> str:
        """Like skip_reason, from what the call site says beside its SQL: "other_engine" when cheap evidence there
        speaks against this engine although discover labelled the site with it on weak grounds."""
        return ""

    def canonical_table(self, name: str) -> str:
        """One spelling per table: the sandbox has a single database."""
        name = name.strip().replace("`", "").replace('"', "")
        return name[len("default."):] if name.lower().startswith("default.") else name

    def merge_scripts(self, best_sql: str, other_sqls: list[str]) -> tuple[str, list[str]]:
        """Fold what other batches' definitions of the same table carry beyond columns into the chosen one.
        Returns the script and short notes on what was added."""
        return best_sql, []

    def score_bonus(self, site: dict) -> float:
        """Engine-specific shortlist weight for one call site, added to the generic score."""
        return 0.0

    def prompt_context(self, inventory: dict, names: set[str]) -> str:
        """Extra text for the rank prompt (index statements found in the repo, for example)."""
        return ""

    def rank_schema(self, schema: dict) -> dict:
        """The rank output schema narrowed to this engine's variant kinds and cause codes."""
        out = copy.deepcopy(schema)
        cand = out["properties"]["candidates"]["items"]["properties"]
        cand["variants"]["items"]["properties"]["kind"]["enum"] = list(self.variant_kinds)
        cand["causes"]["items"]["properties"]["code"]["enum"] = list(self.cause_codes)
        return out


class ClickHouse(Engine):
    name = "clickhouse"
    label = "ClickHouse"
    variant_kinds = ("rewrite", "skip_index", "projection", "ordering_key", "materialized_view", "column_type")
    cause_codes = ("key_not_used", "no_partition_pruning", "final_merge", "wide_read", "heavy_columns", "per_row_function", "full_sort",
                   "offset_paging", "leading_wildcard", "in_loop", "unbounded_result", "repeated_read", "join_order",
                   "skip_index_ineffective", "cross_tenant_scan", "other")
    delivery = {"rewrite": "code patch", "skip_index": "migration", "projection": "migration + storage cost",
                "ordering_key": "migration plan, manual", "materialized_view": "migration + code patch", "column_type": "migration"}
    limits = (
        "Single ClickHouse server: Distributed, Replicated and Shared engines were replaced by plain local tables.",
        "Measured right after loading in several batches, without forcing a merge.",
        "Data is generated from the profile, so results show how a query scales, not an absolute production speedup.",
    )
    evidence = "rows and bytes read are the evidence"

    image = "docker.io/clickhouse/clickhouse-server"
    default_version = "25.8"
    # 24.8: the table setting deduplicate_merge_projection_mode (a projection on a ReplacingMergeTree) and the JSON
    # column type (behind allow_experimental_json_type there, which the sandbox turns on when a definition needs it).
    # Run end to end on 24.8, 25.3, 25.8 and 26.3.
    min_version = (24, 8)
    tested_version = (26, 6)
    min_reason = "a projection on a deduplicating table needs deduplicate_merge_projection_mode, which 24.8 added"

    def sandbox(self, version: str, runtime: str | None = None):
        from .clickhouse import ClickHouseSandbox
        return ClickHouseSandbox(version, runtime=runtime)

    def table_access(self, create_sql, name, baseline_sql, rows_estimate=None):
        from ..access import table_access
        return table_access(create_sql, name, baseline_sql, rows_estimate)

    def variant_extras(self, variant: dict) -> dict:
        from ..access import new_order_by
        return {"new_order_by": new_order_by(variant.get("setup_sql") or []) if variant["kind"] in ("ordering_key", "projection") else []}


class Postgres(Engine):
    name = "postgres"
    label = "PostgreSQL"
    rank_prompt = "rank_postgres"
    profile_prompt = "profile_postgres"
    variant_kinds = ("rewrite", "index", "materialized_view", "column_type", "partitioning")
    cause_codes = ("seq_scan", "non_sargable", "missing_join_index", "partial_index_match", "not_covering", "or_conditions",
                   "count_scan", "correlated_subquery", "no_gin_index") + COMMON_CAUSES
    delivery = {"rewrite": "code patch", "index": "migration", "materialized_view": "migration + code patch", "column_type": "migration",
                "partitioning": "migration plan, manual"}
    limits = (
        "Single bare PostgreSQL server with default planner settings; production settings (work_mem, random_page_cost) can change a plan.",
        "Measured with parallel query and JIT off, right after VACUUM ANALYZE: no bloat, no dead rows, a complete visibility map.",
        "Parameters are sent as typed literals, so the planner sees each value; a prepared statement on a generic plan can differ.",
        "Extensions the image does not ship, foreign keys, CHECK constraints, triggers and row-level security are left out of the sandbox tables.",
        "Data is generated from the profile, so results show how a query scales, not an absolute production speedup.",
    )
    evidence = "rows scanned and buffers touched are the evidence"
    # tokens that only ClickHouse SQL has: discover labels a few such files postgres when the driver cannot be told apart
    _NOT_POSTGRES = re.compile(
        CH_FINAL + r"|\bPREWHERE\b|\bFORMAT\s+(?:JSON\w*|TSV\w*|CSV\w*|Null)\b|\b(?:toUInt\d+|toInt\d+|toDate(?:Time(?:64)?)?|toStartOf\w+|"
        r"arrayJoin|countIf|sumIf|uniq(?:Exact)?|argMax|argMin|JSONExtract\w*|toString|notEmpty|multiIf|groupArray)\s*\(|"
        r"\{\w+:(?:U?Int\d+|String|DateTime\w*|Array\(|UUID|Date)\b|"
        # and SQLite's own: its catalog, pragmas, conflict clauses and autoincrement keyword
        r"\bsqlite_(?:master|schema|sequence)\b|^\s*PRAGMA\b|\bINSERT\s+OR\s+(?:REPLACE|IGNORE|ABORT|FAIL|ROLLBACK)\b|\bAUTOINCREMENT\b", re.I)
    # labels that rest on the project's default or a package's other files, not on the statement or its handle
    _WEAK_BASES = ("project_choice", "inferred", "default", "package", "")

    def sandbox(self, version: str, runtime: str | None = None):
        from .postgres import PostgresSandbox
        return PostgresSandbox(version, runtime=runtime)

    def table_access(self, create_sql, name, baseline_sql, rows_estimate=None):
        from ..access_postgres import table_access
        return table_access(create_sql, name, baseline_sql, rows_estimate)

    def variant_extras(self, variant: dict) -> dict:
        """`new_order_by` carries the new index's columns, so a console that draws "key before -> after" draws the index."""
        from ..access_postgres import new_index, new_partition_by
        setup = variant.get("setup_sql") or []
        out: dict = {"new_order_by": []}
        ix = new_index(setup) if variant["kind"] in ("index", "materialized_view", "partitioning", "column_type") else None
        if ix:
            out["new_index"] = ix
            if variant["kind"] == "index":
                out["new_order_by"] = ix["columns"]
        if variant["kind"] == "partitioning":
            out["new_partition_by"] = new_partition_by(setup)
        return out

    # a locking read is part of a write path, and catalog queries are not application data
    _NOT_A_CANDIDATE = re.compile(r"\bpg_catalog\.|\bpg_(?:class|namespace|locks|stat_\w+|advisory\w*)\b", re.I)
    _WHERE = re.compile(r"\bWHERE\b(.*)", re.I | re.S)
    _SIGNALS = (
        # a function or cast around a column in a predicate: the classic way to lose an index
        (re.compile(r"\b(?:lower|upper|date|date_trunc|coalesce|btrim|trim|to_char)\s*\(\s*[\w.]+[^)]*\)\s*(?:=|<|>|LIKE|ILIKE|IN\b|BETWEEN\b)", re.I), 1.5),
        (re.compile(r"[\w.\"]+::(?:text|varchar|date)\s*(?:=|LIKE|ILIKE|IN\b)", re.I), 1.5),
        (re.compile(r"->>?\s*'[^']+'\s*\)?\s*(?:=|<|>|LIKE|ILIKE|IN\b|IS\b)", re.I), 1.0),          # filter on a jsonb field
        (re.compile(r"\bILIKE\b", re.I), 1.0),
        (re.compile(r"\bNOT\s+IN\s*\(\s*SELECT\b|\bNOT\s+EXISTS\b", re.I), 0.5),
        (re.compile(r"\bOR\b", re.I), 0.5),
    )

    image = "docker.io/library/postgres"
    default_version = "17"
    # 12: pg_attribute.attgenerated and pg_partition_tree() (12); hashint8extended, sha512() and the jit setting (11);
    # attidentity and extended statistics (10); max_parallel_workers_per_gather (9.6).
    min_version = (12,)
    tested_version = (18,)
    min_reason = "its catalog queries need pg_attribute.attgenerated and pg_partition_tree, both from 12"
    _LOCKING = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b", re.I)

    def skip_reason(self, sql: str) -> str:
        sql = sql or ""
        if self._NOT_POSTGRES.search(sql):
            return "other_engine"
        if self._LOCKING.search(sql):
            return "not_a_read"
        return "no_table" if self._NOT_A_CANDIDATE.search(sql) else ""

    def site_skip_reason(self, site: dict) -> str:
        """A Go call whose statement takes `?` placeholders, labelled PostgreSQL only on the project's or the
        package's word: no database/sql driver for PostgreSQL accepts `?` (discover records `binds` when no library
        of the package rewrites them: discover.engine_go.qmark_binds)."""
        if site.get("binds") == "qmark" and site.get("engine_basis", "") in self._WEAK_BASES:
            return "other_engine"
        return ""

    def canonical_table(self, name: str) -> str:
        """`public.t` and `t` are the same table on the sandbox's default search path; other schemas are kept."""
        name = name.strip().replace('"', "")
        return name[len("public."):] if name.lower().startswith("public.") else name

    def merge_scripts(self, best_sql: str, other_sqls: list[str]) -> tuple[str, list[str]]:
        """A Postgres definition is a script. Batches that ran side by side can each know a different subset of a
        table's indexes and enum types: add the CREATE INDEX and CREATE TYPE statements only the others have.
        Indexes are matched by name, then by what they index; a missing index would let a variant "win" by re-adding it."""
        from .pg_ddl import parse_index, split_statements, statement_kind

        def index_key(stmt: str):
            ix = parse_index(stmt)
            return (ix.name, (ix.method, tuple(c.text for c in ix.columns), tuple(ix.include), ix.where)) if ix else (stmt, stmt)

        have = split_statements(best_sql)
        names = {index_key(s)[0] for s in have if statement_kind(s) in ("index", "unique_index")}
        shapes = {index_key(s)[1] for s in have if statement_kind(s) in ("index", "unique_index")}
        types = {" ".join(s.split()[:3]).lower() for s in have if statement_kind(s) == "type"}
        add_types, add_indexes = [], []
        for other in other_sqls:
            for stmt in split_statements(other):
                kind = statement_kind(stmt)
                if kind in ("index", "unique_index"):
                    name, shape = index_key(stmt)
                    if name not in names and shape not in shapes:
                        names.add(name)
                        shapes.add(shape)
                        add_indexes.append(stmt)
                elif kind == "type":
                    head = " ".join(stmt.split()[:3]).lower()
                    if head not in types:
                        types.add(head)
                        add_types.append(stmt)
        if not add_types and not add_indexes:
            return best_sql, []
        script = ";\n".join(add_types + [s for s in have] + add_indexes)
        notes = ([f"{len(add_indexes)} index{'es' if len(add_indexes) > 1 else ''} added"] if add_indexes else []) + \
                ([f"{len(add_types)} type{'s' if len(add_types) > 1 else ''} added"] if add_types else [])
        return script, notes

    def score_bonus(self, site: dict) -> float:
        """Favour reads whose shape tends to defeat indexes, and reads the agent can actually make runnable."""
        sql = site.get("sql") or ""
        where = self._WHERE.search(sql)
        tail = where.group(1) if where else ""
        s = sum(weight for pattern, weight in self._SIGNALS if pattern.search(tail))
        if re.search(r"\bORDER\s+BY\b", sql, re.I) and re.search(r"\bLIMIT\b", sql, re.I):
            s += 1.0                                   # top-N: needs an index in sort order
        if re.search(r"\bcount\s*\(\s*(?:\*|DISTINCT\b)", sql, re.I):
            s += 0.5
        if re.search(r"\(\s*SELECT\b[^()]*\bWHERE\b[^()]*=\s*\w+\.\w+", sql, re.I):
            s += 0.5                                   # a subquery that refers to the outer row
        # every run-time fragment is something the agent has to reconstruct; a query made of them rarely becomes runnable
        s -= min(sql.count("«") * 0.75, 4.0)
        s -= 3.0 if len(site.get("tables") or []) > 10 else 0.0
        s -= 2.0 if len(sql) > 6000 else 0.0
        return s

    def prompt_context(self, inventory: dict, names: set[str]) -> str:
        from .pg_hints import index_hints
        root = (inventory.get("repo") or {}).get("root") or ""
        return index_hints(root, names) if root else "(repository root unknown: search for CREATE INDEX yourself)"


class Sqlite(Engine):
    """SQLite inside the application's process. The sandbox is a database file in this process (engines/sqlite.py): no
    container and no image; the version is the SQLite library this Python runs on."""
    name = "sqlite"
    label = "SQLite"
    rank_prompt = "rank_sqlite"
    profile_prompt = "profile_sqlite"
    in_process = True
    auto = False              # `codecop scan --engine auto` runs it only when no server engine has sites (multi.pick)
    variant_kinds = ("rewrite", "index", "column_type")
    cause_codes = ("full_scan", "no_usable_index", "temp_btree_sort", "automatic_index", "non_sargable", "or_conditions",
                   "not_covering", "count_scan", "correlated_subquery") + COMMON_CAUSES
    delivery = {"rewrite": "code patch", "index": "migration", "column_type": "migration"}
    limits = (
        "SQLite in this process, on the library Python links; the application's own SQLite build, version, page size and pragmas "
        "(cache_size, mmap_size, journal mode) can differ, and so can its plans.",
        "No ANALYZE was run: like most applications, the planner has no sqlite_stat1 and uses its own estimates. An application "
        "that runs ANALYZE or PRAGMA optimize can get other plans.",
        "Pages are the pages a statement asked the pager for (cache hits plus misses) times the page size; 'rows' are rows a "
        "full table scan stepped over, so a statement that only searches indexes reads 0 such rows. Pages decide.",
        "A statement costs no network round trip in SQLite: batching N statements into one saves their per-statement work "
        "(prepare, bind, step), not network time.",
        "Foreign keys, CHECK constraints and triggers are left out of the sandbox tables.",
        "Data is generated from the profile, so results show how a query scales, not an absolute production speedup.",
    )
    evidence = "pages asked of the pager and full-scan rows are the evidence"
    # in-process: there is no image, and every version runs on the library at hand
    image = ""
    default_version = ""
    min_version = ()
    tested_version = ()
    work_dir: str | None = None            # where the sandbox's database file is made; cli bench sets the run's out dir
    _NOT_SQLITE = re.compile(
        CH_FINAL + r"|\bPREWHERE\b|\{\w+:(?:U?Int\d+|String|DateTime\w*|Array\(|UUID|Date)\b|\b(?:toUInt\d+|toDateTime|arrayJoin|countIf|argMax)\s*\(|"
        r"\bILIKE\b|::\s*[a-z]|\bpg_catalog\.|\bjsonb_\w+\s*\(|\bDISTINCT\s+ON\b|\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b", re.I)
    _CATALOG = re.compile(r"\bsqlite_(?:master|schema|sequence|stat\d)\b|^\s*PRAGMA\b", re.I)

    def sandbox(self, version: str, runtime: str | None = None):
        from .sqlite import SqliteSandbox
        return SqliteSandbox(version, runtime=runtime, work_dir=self.work_dir)

    def supported_text(self) -> str:
        import sqlite3
        return f"in-process, on the SQLite library this Python links ({sqlite3.sqlite_version})"

    def resolve_version(self, requested: str | None, source: str = "") -> dict:
        import sqlite3
        asked = (requested or "").strip()
        have = sqlite3.sqlite_version
        note = (f"the repository targets SQLite {asked}; benchmarked in-process on the SQLite library this Python links, {have}"
                if asked and version_numbers(asked)[:2] != version_numbers(have)[:2] else "")
        return {"engine": self.name, "requested": asked, "source": source, "version": have, "image": "", "changed": bool(note),
                "reason": "library" if note else "", "note": note}

    def fallback_version(self, resolved: dict, why: str) -> dict:
        return resolved

    def table_access(self, create_sql, name, baseline_sql, rows_estimate=None):
        from ..access_postgres import table_access
        from .sqlite import normalize_ddl
        out = table_access(normalize_ddl(create_sql or ""), name, baseline_sql, rows_estimate)
        out["engine"] = "sqlite"
        return out

    def variant_extras(self, variant: dict) -> dict:
        from ..access_postgres import new_index
        from .sqlite import normalize_ddl
        out: dict = {"new_order_by": []}
        ix = new_index([normalize_ddl(s) for s in variant.get("setup_sql") or []]) if variant["kind"] == "index" else None
        if ix:
            out["new_index"] = ix
            out["new_order_by"] = ix["columns"]
        return out

    def skip_reason(self, sql: str) -> str:
        sql = sql or ""
        if self._NOT_SQLITE.search(sql):
            return "other_engine"
        return "no_table" if self._CATALOG.search(sql) else ""

    def canonical_table(self, name: str) -> str:
        """`main.t` and `t` are the same table; quoting does not matter."""
        name = name.strip().replace('"', "").replace("`", "").replace("[", "").replace("]", "")
        return name.split(".", 1)[1] if name.lower().startswith(("main.", "temp.")) else name

    def score_bonus(self, site: dict) -> float:
        """Reads SQLite tends to run as a full scan, and the per-row reads of a loop (the main cost in-process)."""
        sql = site.get("sql") or ""
        where = re.search(r"\bWHERE\b(.*)", sql, re.I | re.S)
        tail = where.group(1) if where else ""
        s = 0.0
        if re.search(r"\b(?:lower|upper|substr|trim|date|datetime|strftime|json_extract|coalesce|ifnull)\s*\(\s*[\w.]+", tail, re.I):
            s += 1.5
        if re.search(r"\bLIKE\s+'%|\bLIKE\s+\?\s*\|\|", tail, re.I) or re.search(r"'%'\s*\|\|", tail):
            s += 1.0
        if re.search(r"\bORDER\s+BY\b", sql, re.I) and re.search(r"\bLIMIT\b", sql, re.I):
            s += 1.0
        if re.search(r"\bOR\b", tail, re.I):
            s += 0.5
        if site.get("in_loop") or site.get("loop_context"):
            s += 1.0
        s -= min(sql.count("«") * 0.75, 4.0)
        return s

    def merge_scripts(self, best_sql: str, other_sqls: list[str]) -> tuple[str, list[str]]:
        from ..sqlite_views import merge_scripts
        return merge_scripts(best_sql, other_sqls)

    def prompt_context(self, inventory: dict, names: set[str]) -> str:
        from .pg_hints import index_hints
        root = (inventory.get("repo") or {}).get("root") or ""
        return index_hints(root, names) if root else "(repository root unknown: search for CREATE INDEX yourself)"


class Mongo(Engine):
    """MongoDB: one standalone mongod in a container (engines/mongodb.py). A statement is the database command the code
    sends, as JSON, never SQL; documents and index keys examined decide."""
    name = "mongodb"
    label = "MongoDB"
    auto = False              # `--engine mongodb` only, until a hand audit
    variant_kinds = ("index",)
    cause_codes = ("collection_scan", "blocking_sort", "no_usable_index") + COMMON_CAUSES
    delivery = {"index": "schema index"}
    limits = (
        "One standalone mongod with a small cache: no replica set, no sharding, no transactions; a hosted cluster's network "
        "distance, working set and replica lag are not in the sandbox.",
        "Documents and index keys examined (explain, executionStats) decide; time in the sandbox is supporting evidence only.",
        "Indexes are those declared in the code CodeCop read; one made by hand or by another application is not seen. TTL "
        "indexes are built and delete nothing while the sandbox lives.",
        "Documents are generated from the profile; array lengths and field sizes the profile does not state are assumed.",
    )
    evidence = "documents and index keys examined are the evidence"
    default_version = "8.0"
    min_version = (6, 0)
    tested_version = (8, 0)
    min_reason = "the harness's explain and aggregate forms are those of 6.0 and newer"

    @property
    def image(self) -> str:
        import os
        return os.environ.get("CODECOP_MONGO_IMAGE") or "docker.io/library/mongo"

    def sandbox(self, version: str, runtime: str | None = None):
        from .mongodb import MongoSandbox
        return MongoSandbox(version, runtime=runtime, image=self.image_for(version))

    def skip_reason(self, sql: str) -> str:
        return "" if (sql or "").lstrip().startswith("{") else "other_engine"

    def table_access(self, create_sql, name, baseline_sql, rows_estimate=None):
        return {"table": name, "engine": "mongodb", "order_by": [], "partition_by": "", "rows_estimate": rows_estimate, "filters": []}


def sql_dialect(engine: str) -> str:
    """The sqlglot dialect CodeCop reads an engine's statements with (ClickHouse when nothing better is known)."""
    return engine if engine in ("clickhouse", "postgres", "sqlite") else "clickhouse"


def version_numbers(text: str) -> tuple[int, ...]:
    """'15.6' -> (15, 6); '16-alpine' -> (16,); '26.3.62.3' -> (26, 3, 62, 3); 'latest' -> ()."""
    m = re.match(r"\s*v?(\d+(?:\.\d+)*)", text or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def sandbox_plan(engine_name: str, requested: str | None, source: str = "", *, runtime: str | None = None, pull: bool = True,
                 log=lambda msg: None) -> dict:
    """The version a run will be benchmarked on, with its image checked: `resolve_version` plus `image_ok`, `image_state`.

    When the image of the chosen version can not be had (a version that was never published), the engine's default
    is tried, and the note says so. Raises SandboxError when there is no container runtime; `image_ok` False means
    nothing can be benchmarked on this machine as it is."""
    eng = get(engine_name)
    plan = eng.resolve_version(requested, source)
    if getattr(eng, "in_process", False):
        return {**plan, "image_ok": True, "image_state": "in-process", "runtime": "in-process"}
    if not eng.min_version:
        return {**plan, "image_ok": False, "image_state": f"no sandbox adapter for engine '{engine_name}'", "runtime": ""}
    rt = runtime or find_runtime()
    ok, state = image_ready(plan["image"], rt, pull, log)
    if not ok and plan["version"] != eng.default_version:
        second = eng.fallback_version(plan, state)
        ok2, state2 = image_ready(second["image"], rt, pull, log)
        if ok2:
            plan, ok, state = second, ok2, state2
    return {**plan, "image_ok": ok, "image_state": state, "runtime": rt}


ENGINES: dict[str, Engine] = {"clickhouse": ClickHouse(), "postgres": Postgres(), "sqlite": Sqlite(), "mongodb": Mongo()}
ALIASES = {"postgresql": "postgres", "pg": "postgres", "ch": "clickhouse", "sqlite3": "sqlite", "mongo": "mongodb"}


class Unsupported(Engine):
    """An engine discover can label but nothing can benchmark yet. rank still builds a prompt for it, as it always did."""
    variant_kinds = ClickHouse.variant_kinds
    cause_codes = ClickHouse.cause_codes
    evidence = ClickHouse.evidence

    def __init__(self, name: str):
        self.name = self.label = name

    def sandbox(self, version: str, runtime: str | None = None):
        raise SandboxError(f"No sandbox adapter for engine '{self.name}'. Supported: {', '.join(ENGINES)}.")

    def table_access(self, create_sql, name, baseline_sql, rows_estimate=None):
        return {"table": name, "engine": "", "order_by": [], "partition_by": "", "rows_estimate": rows_estimate, "filters": []}


def get(name: str) -> Engine:
    key = ALIASES.get((name or "").lower(), (name or "").lower())
    return ENGINES.get(key) or Unsupported(name or "")


def supported() -> list[str]:
    return list(ENGINES)
