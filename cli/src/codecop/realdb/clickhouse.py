"""A real ClickHouse, read-only, over its HTTP interface with the standard library.

Every request carries `readonly=1` and the statement's limits as URL settings, so the server
refuses anything that is not a read and stops a read that costs too much. With `readonly=1` a
statement cannot lift those settings itself. Credentials go in headers, never in the URL.

The statements below are the whole list of what this module can send for tiers A and B. Their
text is constant. Tier C does not exist for ClickHouse: a normalized query text is not runnable
(literals are `?`), and EXPLAIN evaluates scalar subqueries, so nothing derived from the workload
is sent.
Tier D (sample.py) builds its statements from catalog identifiers and needs an explicit flag.
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import time
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request

from . import (CATALOG_LIMITS, COLUMN_LIMITS, FAILURE_LIMITS, INSERT_LIMITS, MINUTE_LIMITS, PARTITION_LIMITS, PULL_DEFAULTS, REPEAT_LIMITS,
               RESOURCE_LIMITS, SELECTED_LIMITS, SPREAD_LIMITS, TAG_LIMITS, TEXT_LIMITS, WORKLOAD_LIMITS, Audit, Connection, DbError, Limits, Refused, Statement, check_statement,
               with_limits, TLS_MODES, TLS_VERIFY_HINT, tls_attempts)

SYSTEM_DATABASES = ("system", "INFORMATION_SCHEMA", "information_schema")
# Engines whose CREATE statement holds only schema. Anything else (dictionaries, Kafka, S3, MySQL, URL...) can
# carry an address or a secret in its definition, so its definition is not fetched at all.
SCHEMA_ONLY_ENGINES = ("View", "MaterializedView", "Distributed", "Null", "Memory", "Log", "TinyLog", "StripeLog", "Buffer",
                       "Merge", "Set", "Join")
_ENGINES = ", ".join(f"'{e}'" for e in SCHEMA_ONLY_ENGINES)
_SCOPE = "database IN ({dbs:Array(String)})"
_LOG_LOCAL = "system.query_log"
_LOG_CLUSTER = "clusterAllReplicas('default', system.query_log)"
_WINDOW = ("event_date >= toDate(now() - toIntervalHour({from_hours:UInt32})) AND event_time >= now() - toIntervalHour({from_hours:UInt32}) "
           "AND event_time < now() - toIntervalHour({to_hours:UInt32}) AND type = 'QueryFinish' AND is_initial_query")
# the same window over the runs that failed while running (ch.workload.failures): its rows are not in _WINDOW
_FAILED_WINDOW = _WINDOW.replace("type = 'QueryFinish'", "type = 'ExceptionWhileProcessing'")


def _workload(suffix: str, source: str) -> list[Statement]:
    return [
        Statement(f"ch.workload.volume{suffix}", "B",
                  f"SELECT count() AS queries, min(event_time) AS first_seen, max(event_time) AS last_seen FROM {source} WHERE {_WINDOW}",
                  "How many finished queries the log holds for the window, to size the window before aggregating.", WORKLOAD_LIMITS),
        Statement(f"ch.workload.kinds{suffix}", "B",
                  "SELECT query_kind AS kind, count() AS executions, uniq(normalized_query_hash) AS shapes, sum(read_rows) AS sum_read_rows, "
                  "sum(read_bytes) AS sum_read_bytes, sum(query_duration_ms) AS total_ms, sum(written_rows) AS sum_written_rows "
                  f"FROM {source} WHERE {_WINDOW} GROUP BY kind ORDER BY sum_read_bytes DESC LIMIT 50",
                  "Totals per kind of statement, so each query's share of the load can be stated.", WORKLOAD_LIMITS),
        Statement(f"ch.workload.top{suffix}", "B",
                  "SELECT * FROM (SELECT *, row_number() OVER (ORDER BY sum_read_bytes DESC) AS by_bytes, "
                  "row_number() OVER (ORDER BY executions DESC) AS by_executions, row_number() OVER (ORDER BY total_ms DESC) AS by_time FROM ("
                  "SELECT toString(normalized_query_hash) AS hash, count() AS executions, sum(query_duration_ms) AS total_ms, "
                  "round(avg(query_duration_ms), 1) AS avg_ms, round(quantile(0.95)(query_duration_ms), 1) AS p95_ms, "
                  "sum(read_rows) AS sum_read_rows, sum(read_bytes) AS sum_read_bytes, max(read_bytes) AS max_read_bytes, "
                  "sum(result_rows) AS sum_result_rows, sum(result_bytes) AS sum_result_bytes, max(memory_usage) AS max_memory, "
                  "round(avg(memory_usage)) AS avg_memory, "
                  "uniq(user) AS users, groupUniqArrayArray(12)(tables) AS tables, toString(min(event_time)) AS first_seen, "
                  "toString(max(event_time)) AS last_seen "
                  f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' GROUP BY normalized_query_hash)) "
                  "WHERE by_bytes <= {top:UInt32} OR by_executions <= {top:UInt32} OR by_time <= {top:UInt32} ORDER BY by_bytes",
                  "The heaviest and the most frequent SELECT shapes, aggregated on the server by normalized query hash. No query text.",
                  WORKLOAD_LIMITS),
        Statement(f"ch.workload.texts{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, any(substring(normalizeQuery(query), 1, {text_chars:UInt32})) AS text, "
                  f"any(length(query)) AS length FROM {source} WHERE {_WINDOW} "
                  "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                  "One normalized text per shape: the server replaces every literal with `?` before the text leaves it. Cut at "
                  "db_pull.text_max_chars characters.", TEXT_LIMITS),
        # The application's own labels of a statement, read from log_comment (set by the driver per query, or SETTINGS
        # log_comment = '...' in the text). Only a call-site tag (`codecop:<file>:<line>` or `codecop:<function>`) is returned by
        # the first; the second returns the labels as written and stays on the machine. See docs/query-tags.md.
        Statement(f"ch.workload.tags{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, extract(log_comment, '(?:codecop|qopt):([A-Za-z0-9_.:/-]{1,80})') AS tag, "
                  f"count() AS executions, sum(read_bytes) AS sum_read_bytes FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                  "AND normalized_query_hash IN ({hashes:Array(UInt64)}) AND log_comment != '' GROUP BY hash, tag HAVING tag != '' LIMIT 50000",
                  "Call-site tags per shape: only the text that matches codecop:<tag> (or qopt:<tag>, from before the rename; letters, digits and _.:/- up to 80 characters) "
                  "leaves the server, never the rest of the label.", TAG_LIMITS, optional=True),
        Statement(f"ch.workload.comments{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, topK(3)(substring(log_comment, 1, 120)) AS comments, count() AS executions "
                  f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' AND normalized_query_hash IN ({{hashes:Array(UInt64)}}) "
                  "AND log_comment != '' GROUP BY hash LIMIT 50000",
                  "The application's own labels per shape, as written (the three most frequent, 120 characters each). They can hold "
                  "a value, so they stay on this machine: never uploaded.", TAG_LIMITS, optional=True),
        Statement(f"ch.workload.clients{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, topK(3)(client_name) AS clients, topK(3)(http_user_agent) AS agents, "
                  f"topK(2)(toString(interface)) AS interfaces FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                  "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY hash LIMIT 50000",
                  "Driver and tool names per shape (clickhouse-go, clickhouse-connect, the command-line client), to tell services "
                  "from people. No account or address column is read. Stays on this machine.", TAG_LIMITS, optional=True),
        *(Statement(f"ch.workload.spread{form}{suffix}", "B",
                    "SELECT toString(normalized_query_hash) AS hash, "
                    f"{fn}(0.5, 0.9, 0.99)(read_rows) AS read_rows_q, {fn}(0.5, 0.9, 0.99)(read_bytes) AS read_bytes_q, "
                    f"{fn}(0.5, 0.9, 0.99)(result_rows) AS result_rows_q, countIf(result_rows = 0) AS no_result_runs, "
                    "countIf(read_rows = 0) AS no_read_runs, sumIf(read_bytes, result_rows = 0) AS no_result_read_bytes, "
                    "sumIf(read_rows, result_rows = 0) AS no_result_read_rows, countIf(result_rows > 0) AS result_runs, "
                    "sumIf(read_bytes, result_rows > 0) AS result_read_bytes, sumIf(read_rows, result_rows > 0) AS result_read_rows "
                    f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                    "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                    f"The spread per shape: median, 90th and 99th percentile of rows read, bytes read and rows returned per run, how "
                    f"many runs read or returned nothing, and the rows and bytes read by the runs that returned nothing and by the "
                    f"others. {why} Integers only.", SPREAD_LIMITS, optional=True)
          for form, fn, why in (("", "quantilesExact", "Exact: holds every run's three values in memory, so it is used up to a number of runs."),
                                ("_tdigest", "quantilesTDigest", "Approximate (t-digest): memory does not grow with the runs; used above that number."))),
        *(Statement(f"ch.workload.selected{form}{suffix}", "B",
                    "SELECT toString(normalized_query_hash) AS hash, count() AS runs, "
                    f"avg({ev('SelectedParts')}) AS selected_parts, avg({ev('SelectedMarks')}) AS selected_marks, "
                    f"avg({ev('SelectedPartsTotal')}) AS selected_parts_total, avg({ev('SelectedMarksTotal')}) AS selected_marks_total, "
                    f"avg({ev('SelectedRanges')}) AS selected_ranges, max({has('SelectedPartsTotal')}) AS counts_parts_total, "
                    f"max({has('SelectedMarksTotal')}) AS counts_marks_total "
                    f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                    "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                    f"Parts, marks and ranges a run selects, and the parts and marks it chose them from, averaged per shape{note}: a "
                    "filtered shape that still selects nearly all of them does not use the table's key. Reads the ProfileEvents column, "
                    "so its window is cut to a number of log rows first.", SELECTED_LIMITS, optional=True)
          for form, ev, has, note in (
              ("", lambda e: f"ProfileEvents['{e}']", lambda e: f"mapContains(ProfileEvents, '{e}')", ""),
              ("_arrays", lambda e: f"ProfileEvents.Values[indexOf(ProfileEvents.Names, '{e}')]", lambda e: f"has(ProfileEvents.Names, '{e}')",
               " (servers that keep ProfileEvents as two arrays, not a Map)"))),
        Statement(f"ch.workload.columns{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, groupUniqArrayArray({columns_per_shape:UInt32})(columns) AS columns_read, "
                  "groupUniqArrayArray({columns_per_shape:UInt32})(projections) AS projections_used, countIf(notEmpty(projections)) AS projection_runs, "
                  f"count() AS runs FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                  "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                  "The columns a shape reads and the projections it used (names only, at most db_pull.columns_per_shape of each), and how "
                  "many runs used a projection. Database prefixes are removed before anything is written.", COLUMN_LIMITS, optional=True),
        Statement(f"ch.workload.repeats{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, count() AS runs, uniq(cityHash64(query)) AS statements, "
                  f"uniq(toStartOfMinute(event_time)) AS minutes FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                  "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                  "Runs per distinct full statement (values included) and the minutes a shape was active: the same statement sent again "
                  "and again is polling or a missing cache. Only the two counts leave the server, never a text or a hash of one. Reads "
                  "the query column, so its window is cut to a number of log rows first.", REPEAT_LIMITS, optional=True),
        Statement(f"ch.workload.minutes{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, toUInt32(toStartOfMinute(event_time)) AS minute, count() AS runs "
                  f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' AND normalized_query_hash IN ({{hashes:Array(UInt64)}}) "
                  "GROUP BY normalized_query_hash, minute ORDER BY hash, minute LIMIT {max_rows:UInt32}",
                  "Runs per minute of the heaviest shapes, to see which statements fire together. Stays on this machine.",
                  MINUTE_LIMITS, optional=True),
        # ---- the resource profile per shape: aggregates per normalized hash, numbers only ----
        *(Statement(f"ch.workload.memory{form}{suffix}", "B",
                    "SELECT toString(normalized_query_hash) AS hash, count() AS runs, "
                    "quantilesTDigest(0.5, 0.95, 0.99)(memory_usage) AS memory_q, max(memory_usage) AS max_memory, "
                    "sum(toFloat64(memory_usage) * query_duration_ms) AS memory_byte_ms, "
                    "quantilesTDigest(0.5, 0.95)(query_duration_ms) AS duration_q, max(query_duration_ms) AS max_ms, "
                    f"{threads} "
                    f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                    "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                    "Peak memory of one run per shape (median, 95th and 99th percentile, max: the memory tracker's figure), memory "
                    "held (peak x time, summed: an upper bound), time quantiles and max, and threads per run" + note
                    + ". No ProfileEvents. Numbers only.", SPREAD_LIMITS, optional=True)
          for form, threads, note in (
              ("_peak_threads", "avg(peak_threads_usage) AS avg_threads, max(peak_threads_usage) AS max_threads",
               " (threads at once, peak_threads_usage)"),
              ("", "avg(length(thread_ids)) AS avg_threads, max(length(thread_ids)) AS max_threads",
               " (threads ever used, for servers without peak_threads_usage)"))),
        *(Statement(f"ch.workload.resources{form}{suffix}", "B",
                    "SELECT toString(normalized_query_hash) AS hash, count() AS runs, "
                    f"sum({ev('UserTimeMicroseconds')}) AS user_us, sum({ev('SystemTimeMicroseconds')}) AS system_us, "
                    f"quantilesTDigest(0.5, 0.95)({ev('UserTimeMicroseconds')} + {ev('SystemTimeMicroseconds')}) AS cpu_us_q, "
                    f"max({ev('UserTimeMicroseconds')} + {ev('SystemTimeMicroseconds')}) AS max_cpu_us, "
                    f"sum({ev('OSCPUVirtualTimeMicroseconds')}) AS os_cpu_us, sum({ev('OSCPUWaitMicroseconds')}) AS cpu_wait_us, "
                    f"sum({ev('OSIOWaitMicroseconds')}) AS io_wait_us, sum({ev('RealTimeMicroseconds')}) AS thread_real_us, "
                    f"sum({ev('OSReadBytes')}) AS disk_read_bytes, sum({ev('NetworkSendBytes')}) AS network_send_bytes, "
                    f"countIf({ev('ExternalSortWritePart')} + {ev('ExternalAggregationWritePart')} > 0) AS spilled_runs, "
                    f"sum({ev('ExternalSortUncompressedBytes')} + {ev('ExternalAggregationUncompressedBytes')}) AS spilled_bytes, "
                    f"max({has('UserTimeMicroseconds')}) AS counts_cpu, max({has('OSCPUVirtualTimeMicroseconds')}) AS counts_os_cpu "
                    f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Select' "
                    "AND normalized_query_hash IN ({hashes:Array(UInt64)}) GROUP BY normalized_query_hash",
                    f"CPU per shape{note}: user and system CPU time (getrusage, counted on every server) summed, its median and 95th "
                    "percentile per run and max; the OS counters (CPU, waiting for a core, waiting on disk; only where the kernel's "
                    "task statistics are on), disk and network bytes, and the runs that spilled a sort or an aggregation to disk. "
                    "Reads the ProfileEvents column, so its window is cut to a number of log rows first.", RESOURCE_LIMITS, optional=True)
          for form, ev, has, note in (
              ("", lambda e: f"ProfileEvents['{e}']", lambda e: f"mapContains(ProfileEvents, '{e}')", ""),
              ("_arrays", lambda e: f"ProfileEvents.Values[indexOf(ProfileEvents.Names, '{e}')]", lambda e: f"has(ProfileEvents.Names, '{e}')",
               " (servers that keep ProfileEvents as two arrays, not a Map)"))),
        *(Statement(f"ch.workload.resource_totals{form}{suffix}", "B",
                    f"SELECT query_kind AS kind, count() AS runs, sum({ev('UserTimeMicroseconds')} + {ev('SystemTimeMicroseconds')}) AS cpu_us, "
                    "sum(toFloat64(memory_usage) * query_duration_ms) AS memory_byte_ms, max(memory_usage) AS max_memory "
                    f"FROM {source} WHERE {_WINDOW} GROUP BY kind ORDER BY cpu_us DESC LIMIT 50",
                    f"All query CPU and memory held per kind of statement over the same window as ch.workload.resources{note}, so a "
                    "shape's share of them can be stated.", RESOURCE_LIMITS, optional=True)
          for form, ev, note in (("", lambda e: f"ProfileEvents['{e}']", ""),
                                 ("_arrays", lambda e: f"ProfileEvents.Values[indexOf(ProfileEvents.Names, '{e}')]", " (ProfileEvents as two arrays)"))),
        Statement(f"ch.workload.failures{suffix}", "B",
                  "SELECT toString(normalized_query_hash) AS hash, count() AS failed_runs, "
                  "countIf(exception_code = 241) AS memory_limit_runs, countIf(exception_code IN (159, 160)) AS timeout_runs, "
                  "max(memory_usage) AS max_memory_failed "
                  f"FROM {source} WHERE {_FAILED_WINDOW} AND query_kind = 'Select' "
                  "GROUP BY normalized_query_hash ORDER BY memory_limit_runs DESC, failed_runs DESC LIMIT {max_rows:UInt32}",
                  "SELECT runs that failed while running, per shape: how many, how many stopped at the memory limit (code 241), how "
                  "many at a time limit (159, 160), and their peak memory. Codes only: the exception text is never selected.",
                  FAILURE_LIMITS, optional=True),
        Statement(f"ch.workload.pressure{suffix}", "B",
                  "SELECT count() AS minutes, quantilesTDigest(0.5, 0.95)(running) AS running_q, max(running) AS max_running, "
                  "quantilesTDigest(0.5, 0.95)(held) AS held_bytes_q, max(held) AS max_held_bytes "
                  "FROM (SELECT toStartOfMinute(event_time) AS minute, sum(query_duration_ms) / 60000 AS running, "
                  f"sum(toFloat64(memory_usage) * query_duration_ms) / 60000 AS held FROM {source} WHERE {_WINDOW} GROUP BY minute)",
                  "How much runs at once: queries running and memory held on average in each minute, as median, 95th percentile and "
                  "max over the window's minutes. One row, no per-shape detail.", WORKLOAD_LIMITS, optional=True),
        Statement(f"ch.workload.inserts{suffix}", "B",
                  "SELECT arrayJoin(arrayFilter(t -> NOT startsWith(t, '_table_function.'), tables)) AS target, count() AS inserts, "
                  "sum(written_rows) AS sum_written_rows, sum(written_bytes) AS sum_written_bytes, "
                  "quantile(0.5)(written_rows) AS median_written_rows, sum(query_duration_ms) AS total_ms "
                  f"FROM {source} WHERE {_WINDOW} AND query_kind = 'Insert' GROUP BY target ORDER BY sum_written_bytes DESC "
                  "LIMIT {max_rows:UInt32}",
                  "Inserts per table they name: how many, rows and bytes written, the median rows of one insert and the time spent, to "
                  "say what a projection or a materialized view would add to each. An insert's rows are its total (its target and the "
                  "views it feeds) and count for every table it names.", INSERT_LIMITS, optional=True),
    ]


STATEMENTS: dict[str, Statement] = {s.id: s for s in [
    Statement("ch.check.server", "check", "SELECT version() AS version, timezone() AS timezone, uptime() AS uptime_s",
              "Server version."),
    Statement("ch.check.settings", "check",
              "SELECT name, value FROM system.settings WHERE name IN ('readonly', 'max_execution_time', 'max_rows_to_read', "
              "'max_bytes_to_read', 'max_result_rows', 'max_memory_usage', 'max_threads', 'priority')",
              "Reads back the limits the server applied to this request, to prove read-only is enforced by the server."),
    Statement("ch.check.grants", "check",
              "SELECT access_type, count() AS grants, countIf(database IS NULL) AS on_all_databases FROM system.grants "
              "WHERE user_name = currentUser() OR role_name IN (SELECT role_name FROM system.current_roles) "
              "GROUP BY access_type ORDER BY access_type LIMIT 300",
              "Which kinds of access the account holds (to report whether it could write without this tool's read-only).", optional=True),
    Statement("ch.check.replicas", "check", "SELECT count() AS replicas, uniqExact(hostName()) AS hosts FROM clusterAllReplicas('default', system.one)",
              "Whether the query log must be read from every replica.", optional=True),
    Statement("ch.check.query_log", "check",
              "SELECT count() AS rows FROM system.query_log WHERE event_date = today() AND event_time >= now() - toIntervalMinute(10)",
              "Whether the query log is visible to the account.", optional=True),
    Statement("ch.check.visible", "check",
              "SELECT name FROM system.tables WHERE database = 'system' AND name IN ('tables', 'columns', 'parts', 'query_log', "
              "'data_skipping_indices', 'projections', 'dictionaries', 'grants', 'processes', 'mutations', 'replicas')",
              "Which system tables exist for the account."),
    Statement("ch.check.capacity", "check",
              "SELECT metric AS name, toString(value) AS value FROM system.asynchronous_metrics "
              "WHERE metric IN ('OSMemoryTotal', 'CGroupMemoryTotal', 'CGroupMaxCPU') "
              "UNION ALL SELECT 'OSCPUCount' AS name, toString(count()) AS value FROM system.asynchronous_metrics WHERE metric LIKE 'OSIdleTimeCPU%' "
              "UNION ALL SELECT name, value FROM system.server_settings WHERE name IN ('max_server_memory_usage', 'max_server_memory_usage_to_ram_ratio', 'max_concurrent_queries')",
              "The server's memory, its memory limit, its processors and how many queries it runs at once, so a shape's peak can be "
              "read against the limit and its CPU against the cores. Names only, numbers back.", optional=True),
    Statement("ch.catalog.databases", "A",
              "SELECT database, count() AS tables, sum(total_rows) AS rows, sum(total_bytes) AS bytes FROM system.tables "
              f"WHERE database NOT IN ({', '.join(repr(d) for d in SYSTEM_DATABASES)}) GROUP BY database ORDER BY bytes DESC LIMIT 2000",
              "Databases with their size, to choose which ones to describe."),
    Statement("ch.catalog.tables", "A",
              "SELECT database, name, engine, "
              f"if(engine LIKE '%MergeTree' OR engine IN ({_ENGINES}), create_table_query, '') AS create_table_query, "
              "sorting_key, partition_key, primary_key, sampling_key, total_rows, total_bytes, "
              "arrayMap((d, t) -> concat(d, '.', t), dependencies_database, dependencies_table) AS feeds "
              f"FROM system.tables WHERE {_SCOPE} ORDER BY database, name LIMIT 20000",
              "Table definitions, keys and sizes. Definitions are fetched only for engines whose definition is schema."),
    Statement("ch.catalog.columns", "A",
              "SELECT database, table, name, type, default_kind, is_in_partition_key, is_in_sorting_key, is_in_primary_key, "
              "is_in_sampling_key, data_compressed_bytes, data_uncompressed_bytes, compression_codec, position "
              f"FROM system.columns WHERE {_SCOPE} ORDER BY database, table, position LIMIT 400000",
              "Columns with their types and bytes on disk."),
    Statement("ch.catalog.parts", "A",
              "SELECT database, table, sum(rows) AS rows, sum(bytes_on_disk) AS bytes_on_disk, "
              "sum(data_uncompressed_bytes) AS uncompressed_bytes, count() AS parts, uniqExact(partition) AS partitions, "
              "min(partition) AS min_partition, max(partition) AS max_partition, toString(max(modification_time)) AS last_modified "
              f"FROM system.parts WHERE active AND {_SCOPE} GROUP BY database, table LIMIT 20000",
              "Rows, bytes, parts and partitions per table."),
    Statement("ch.catalog.partition_parts", "A",
              "SELECT database, table, partition_id, count() AS parts, sum(rows) AS rows, sum(marks) AS marks, "
              "toUInt32(min(modification_time)) AS first_modified, toUInt32(max(modification_time)) AS last_modified "
              f"FROM system.parts WHERE active AND {_SCOPE} GROUP BY database, table, partition_id "
              "ORDER BY database, table, partition_id DESC LIMIT {partitions:UInt32} BY database, table LIMIT {max_rows:UInt32}",
              "Parts, rows and marks per partition, so the sandbox can reproduce the real part layout (many small parts in the newest "
              "partitions) and not the table's average, and when its parts last changed (a partition nothing writes to is closed). "
              "The highest partition ids of each table first.", PARTITION_LIMITS, optional=True),
    Statement("ch.catalog.partition_columns", "A",
              "SELECT database, table, partition_id, column, sum(rows) AS rows, sum(column_data_uncompressed_bytes) AS uncompressed_bytes, "
              "sum(column_data_compressed_bytes) AS compressed_bytes "
              f"FROM system.parts_columns WHERE active AND column_data_uncompressed_bytes > 0 AND {_SCOPE} "
              "GROUP BY database, table, partition_id, column ORDER BY database, table, column, partition_id DESC "
              "LIMIT {partitions:UInt32} BY database, table, column LIMIT {max_rows:UInt32}",
              "Column sizes per partition, to see whether recent rows are heavier than the table's average. Only parts that report a "
              "column's size are summed (a compact part reports zero for every column: that is not a width of zero), so `rows` is the "
              "rows those sizes are for.", PARTITION_LIMITS, optional=True),
    Statement("ch.catalog.skip_indices", "A",
              "SELECT database, table, name, type_full AS type, expr, granularity, data_compressed_bytes "
              f"FROM system.data_skipping_indices WHERE {_SCOPE} LIMIT 20000",
              "Data skipping indexes.", optional=True),
    Statement("ch.catalog.projections", "A",
              f"SELECT database, table, name, type, sorting_key, query FROM system.projections WHERE {_SCOPE} LIMIT 20000",
              "Projections.", optional=True),
    Statement("ch.catalog.dictionaries", "A",
              "SELECT database, name, type, key.names AS key_names, attribute.names AS attribute_names, attribute.types AS attribute_types, "
              f"element_count, bytes_allocated FROM system.dictionaries WHERE {_SCOPE} LIMIT 5000",
              "Dictionaries: shape and size only, never their source.", optional=True),
    *_workload("", _LOG_LOCAL),
    *_workload(".all_replicas", _LOG_CLUSTER),
]}

TAG = re.compile(r"[A-Za-z0-9_.:/-]{1,80}")         # what ch.workload.tags extracts after `codecop:` (docs/query-tags.md)
# the probes of CodeCop's own locality statements (realdb/locality.py), as the server's normalized text keeps them
OWN_STATEMENT = re.compile(r"cityHash64\(_part,\s*_part_offset,")
EMPTY_KEYS = ("no_result_read_bytes", "no_result_read_rows", "result_runs", "result_read_bytes", "result_read_rows")
OPTIONAL_SETTINGS = ("priority", "max_threads", "max_memory_usage", "max_result_rows", "max_bytes_to_read", "max_rows_to_read")
SETTING_IN_ERROR = re.compile(r"[Ss]etting[s]? '?(\w+)'?|'(\w+)' setting|modify '(\w+)'")
SECRET_IN_DDL = re.compile(r"(PASSWORD|SECRET|KEY|TOKEN)\s+'[^']*'", re.I)


def _settings(limits: Limits) -> dict[str, int | str]:
    return {"max_execution_time": limits.seconds, "max_rows_to_read": limits.rows_to_read, "max_bytes_to_read": limits.bytes_to_read,
            "max_result_rows": limits.result_rows, "max_memory_usage": limits.memory_bytes, "max_threads": limits.threads, "priority": 10}


LIMIT_HIT = re.compile(r"TOO_MANY_ROWS|TOO_MANY_BYTES|TIMEOUT_EXCEEDED|MEMORY_LIMIT_EXCEEDED|TOO_MANY_ROWS_OR_BYTES|Limit for|memory limit"
                       r"|TOO_BIG_AST|TOO_DEEP_AST|Max query size exceeded|max_query_size", re.I)
REFUSAL_CODE = re.compile(r"\(([A-Z][A-Z_]{3,})\)")
# which limit a refusal names, first match wins: (pattern, the setting, the Limits field it comes from or None). A server's
# own memory limit (total, for the user) is not one this request sets.
LIMIT_NAMES = (
    (re.compile(r"memory limit \(total\)|\(total\) memory limit|memory limit \(for user\)", re.I), "the server's own memory limit", None),
    (re.compile(r"MEMORY_LIMIT_EXCEEDED|memory limit", re.I), "max_memory_usage", "memory_bytes"),
    (re.compile(r"TIMEOUT_EXCEEDED|Timeout exceeded|estimated query execution time", re.I), "max_execution_time", "seconds"),
    (re.compile(r"TOO_MANY_ROWS_OR_BYTES|Limit for result", re.I), "max_result_rows", "result_rows"),
    (re.compile(r"TOO_MANY_BYTES|bytes to read", re.I), "max_bytes_to_read", "bytes_to_read"),
    (re.compile(r"TOO_MANY_ROWS|rows to read|Limit for rows", re.I), "max_rows_to_read", "rows_to_read"),
    (re.compile(r"TOO_BIG_AST|TOO_DEEP_AST", re.I), "max_ast_elements / max_ast_depth", None),
    (re.compile(r"max query size|max_query_size", re.I), "max_query_size", None),
)


def limit_hit(error: str) -> tuple[str, str | None] | None:
    """(the setting that stopped a statement, the Limits field holding the value sent) or None when no limit did."""
    if not LIMIT_HIT.search(error):
        return None
    for pattern, name, field in LIMIT_NAMES:
        if pattern.search(error):
            return name, field
    return "a limit", None


def refusal_reason(error: str, limits=None) -> str:
    """A refusal as a note may carry it: the limit that stopped it (with the value sent, given `limits`) or the server's
    error code, and nothing else. The message around it can name a table, a column or an account, and a note is printed."""
    hit = limit_hit(error)
    if hit:
        name, field = hit
        if name == "a limit":
            return "a limit stopped it"
        value = getattr(limits, field, None) if limits is not None and field else None
        return f"a limit stopped it: {name}" + (f" ({value:,})" if isinstance(value, int) else "")
    codes = REFUSAL_CODE.findall(error)
    return f"the server refused it ({codes[-1]})" if codes else "the server refused it"


def _quantiles(values) -> list[int] | None:
    """Three whole numbers (median, 90th, 99th percentile), or None when the server returned anything else."""
    try:
        out = [int(round(float(v))) for v in values or []]
    except (TypeError, ValueError, OverflowError):
        return None
    return out if len(out) == 3 and all(v >= 0 for v in out) else None


def _floats(values, n: int) -> list[float] | None:
    """`n` finite numbers of zero or more (a quantiles array), or None when the server returned anything else."""
    try:
        out = [float(v) for v in values or []]
    except (TypeError, ValueError):
        return None
    return out if len(out) == n and all(v >= 0 and v == v and v != float("inf") for v in out) else None


def capacity_of(rows: list[dict]) -> dict:
    """ch.check.capacity's name/value rows as {memory_total_bytes, memory_limit_bytes, cores, max_concurrent_queries};
    a name the server does not have is not there (unknown metric names return no row by design). A server memory limit of
    0 is the default share of the memory (max_server_memory_usage_to_ram_ratio)."""
    got: dict[str, float] = {}
    for r in rows:
        try:
            got[str(r["name"])] = float(r["value"])
        except (KeyError, TypeError, ValueError):
            continue
    total = got.get("CGroupMemoryTotal") or got.get("OSMemoryTotal") or 0
    out: dict = {}
    if total > 0:
        out["memory_total_bytes"] = int(total)
    limit = got.get("max_server_memory_usage") or 0
    ratio = got.get("max_server_memory_usage_to_ram_ratio")
    if limit > 0:
        out["memory_limit_bytes"] = int(limit)
    elif total > 0 and ratio:
        out["memory_limit_bytes"] = int(total * ratio)
        out["memory_limit_from"] = "ratio of memory"
    # CGroupMaxCPU where the server has it (a container's CPU quota), else its processors: one OSIdleTimeCPU<n> metric each
    # (NumberOfCPUCores and NumberOfPhysicalCores are no metric on 24.8, 25.8 or 26.6)
    cores = got.get("CGroupMaxCPU") or got.get("OSCPUCount") or 0
    if cores > 0:
        out["cores"] = round(cores, 2)
    if got.get("max_concurrent_queries"):
        out["max_concurrent_queries"] = int(got["max_concurrent_queries"])
    return out


def _newest_first_cap(counts: list[tuple[int, int]], wanted: int, budget: int) -> int:
    """The most partitions per table (at most `wanted`) for which the rows returned stay within `budget`.
    `counts`: per table (its partitions, rows returned per partition)."""
    def rows(n: int) -> int:
        return sum(min(p, n) * per for p, per in counts)

    if wanted <= 0 or rows(wanted) <= budget:
        return max(wanted, 0)
    lo, hi = 1, wanted
    while lo < hi:                      # the largest n whose rows fit; 1 when even that does not (the total LIMIT then cuts)
        mid = (lo + hi + 1) // 2
        if rows(mid) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def recent_span(hours: float, log_rows: int, budget: int) -> int:
    """The most recent whole hours (at least one) that hold about `budget` of the `log_rows` finished queries of `hours`."""
    return int(max(hours, 1)) if log_rows <= budget else max(int(hours * budget / max(log_rows, 1)), 1)


def short_name(name: str, databases: set[str]) -> str:
    """`database.table.column` (or `database.table.projection`) without the database: what may leave this machine.
    A known database prefix is removed; otherwise a name of three or more parts loses its first."""
    name = str(name)
    head, _, rest = name.partition(".")
    if rest and (head in databases or rest.count(".") >= 1):
        return rest
    return name


def compact_minutes(rows: list[tuple[int, int]]) -> dict:
    """Runs per minute of one shape, as few numbers as possible: `start` (UTC, the first active minute) and either `runs`
    for every minute from there to the last active one (zeros included, when the shape is active at least every other
    minute), or `at` (minutes after `start`) with `runs` beside it."""
    rows = sorted(rows)
    first = rows[0][0] // 60
    offsets = [m // 60 - first for m, _ in rows]
    start = datetime.fromtimestamp(first * 60, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    span = offsets[-1] + 1
    if 2 * len(rows) >= span:
        dense = [0] * span
        for off, (_, n) in zip(offsets, rows):
            dense[off] += n
        return {"start": start, "runs": dense}
    return {"start": start, "at": offsets, "runs": [n for _, n in rows]}


def render_param(value) -> str:
    """A bound value for the HTTP interface (`param_<name>`). The server parses it as the declared type."""
    if isinstance(value, (list, tuple)):
        return "[" + ",".join("'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'" if isinstance(v, str) else str(v) for v in value) + "]"
    return str(value)


class ClickHouseReader:
    engine = "clickhouse"

    def __init__(self, connection: Connection, audit: Audit, *, timeout: int = 90, dry_run: bool = False, settings: dict | None = None):
        self.connection, self.audit, self.timeout, self.dry_run = connection, audit, timeout, dry_run
        self.settings = {**PULL_DEFAULTS, "limits": {}, **(settings or {})}      # realdb.pull_settings: caps and per-statement limits
        self.last_refusal = ""                # why the last optional statement was refused (scrubbed), for a note
        self.dropped: list[str] = []          # limits this server would not let the request set
        self.profile_readonly = False         # the account is read-only by its own profile: no setting can be sent
        self.extra_settings: dict = {}        # set by tier D only (read_overflow_mode)
        # how the server's certificate is checked (realdb.tls_attempts): one context for every request, said on every audit line
        attempts = tls_attempts(connection)
        self.tls_context, self.tls_mode = attempts[0] if attempts else (None, TLS_MODES["plain"])
        audit.tls = self.tls_mode

    def __enter__(self) -> "ClickHouseReader":
        return self

    def __exit__(self, *exc) -> None:
        pass

    # ---- one request -----------------------------------------------------
    def _send(self, sql: str, params: dict, settings: dict) -> tuple[str, dict]:
        c = self.connection
        query = {"readonly": 1, "wait_end_of_query": 1, "default_format": "JSONEachRow", **settings}
        if self.profile_readonly:
            query = {"wait_end_of_query": 1, "default_format": "JSONEachRow"}
        if c.database:
            query["database"] = c.database
        for k, v in params.items():
            query[f"param_{k}"] = render_param(v)
        url = f"{'https' if c.secure else 'http'}://{c.host}:{c.port}/?{urllib.parse.urlencode(query)}"
        headers = {"User-Agent": "codecop-db/1"}
        if c.user:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{c.user}:{c.password.reveal()}".encode()).decode()
        req = urllib.request.Request(url, data=sql.encode("utf-8"), method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.tls_context) as resp:
                body = resp.read().decode("utf-8", "replace")
                summary = json.loads(resp.headers.get("X-ClickHouse-Summary") or "{}")
                return body, summary
        except urllib.error.HTTPError as e:
            raise Refused(c.scrub(e.read().decode("utf-8", "replace").strip()[:600])) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            reason = getattr(e, "reason", e)
            hint = TLS_VERIFY_HINT if isinstance(reason, ssl.SSLCertVerificationError) else ""
            raise DbError(c.scrub(f"Could not reach the database: {type(reason).__name__ if not isinstance(reason, str) else reason}") + hint) from None

    def run(self, statement_id: str, **params) -> list[dict]:
        """Send one statement from the allowlist. Returns its rows. Raises Refused or DbError; both are in the audit file."""
        stmt = with_limits(STATEMENTS[statement_id], self.settings.get("limits"))
        return self.run_statement(stmt, params)

    def run_statement(self, stmt: Statement, params: dict) -> list[dict]:
        check_statement(stmt)
        started = time.monotonic()
        if self.dry_run:
            self.audit.record(stmt, params, started=started, sent=False)
            return []
        settings = {k: v for k, v in {**_settings(stmt.limits), **self.extra_settings}.items() if k not in self.dropped}
        while True:
            try:
                body, summary = self._send(stmt.sql, params, settings)
                break
            except Refused as e:
                # A managed service may forbid changing one of the limits. Drop that one limit and try again;
                # `readonly` is never dropped, and without a time limit nothing is sent.
                named = next((g for m in SETTING_IN_ERROR.finditer(str(e)) for g in m.groups() if g), "")
                if not self.profile_readonly and "Cannot modify" in str(e) and re.search(r"readonly mode|\(READONLY\)", str(e)):
                    # The account's own profile is read-only: the server refuses every setting a request tries to set,
                    # and names whichever it looks at first (max_execution_time, not necessarily readonly). It already
                    # enforces read-only and accepts no settings; that is confirmed from system.settings before going on.
                    self.profile_readonly = True
                    self.dropped = ["every limit (the account's profile is read-only and accepts no settings)"]
                    settings = {}
                    try:      # believe the server's own setting, not the wording of an error
                        body, _ = self._send("SELECT value FROM system.settings WHERE name = 'readonly'", {}, {})
                        confirmed = str(json.loads(body.splitlines()[0]).get("value")) in ("1", "2")
                    except (DbError, ValueError, IndexError):
                        confirmed = False
                    if not confirmed:
                        self.profile_readonly = False
                        self.audit.record(stmt, params, started=started, error="read-only could not be confirmed")
                        raise DbError("The server did not confirm a read-only session; nothing was sent.") from None
                    continue
                if named in OPTIONAL_SETTINGS and named in settings and re.search(r"READONLY|SETTING_CONSTRAINT|should not be changed|Cannot modify", str(e)):
                    settings.pop(named)
                    self.dropped.append(named)
                    continue
                self.audit.record(stmt, params, started=started, error=str(e))
                raise
            except DbError as e:
                self.audit.record(stmt, params, started=started, error=str(e))
                raise
        rows = [json.loads(line) for line in body.splitlines() if line.strip()]
        self.audit.record(stmt, params, started=started, rows=len(rows), read_rows=int(summary.get("read_rows") or 0),
                          read_bytes=int(summary.get("read_bytes") or 0))
        return rows

    def try_run(self, statement_id: str, **params) -> list[dict] | None:
        """For optional statements: None when the server refuses (a table the account cannot see, an older version)."""
        try:
            return self.run(statement_id, **params)
        except Refused as e:
            self.last_refusal = refusal_reason(str(e))
            return None

    # ---- check -----------------------------------------------------------
    def check(self) -> dict:
        """Connect, prove read-only is enforced by the server, and say what the account can see."""
        server = self.run("ch.check.server")[0]
        applied = {r["name"]: r["value"] for r in self.run("ch.check.settings")}
        visible = {r["name"] for r in self.run("ch.check.visible")}
        grants = self.try_run("ch.check.grants")
        replicas = self.try_run("ch.check.replicas")
        self.cluster_readable = replicas is not None
        if replicas:
            # count() alone can be answered by one replica; the distinct host names cannot
            replicas = [{"replicas": max(int(replicas[0].get("replicas") or 0), int(replicas[0].get("hosts") or 0))}]
        self.uptime_s = int(float(server.get("uptime_s") or 0)) or None
        log = self.try_run("ch.check.query_log") if "query_log" in visible else None
        writes = None
        if grants is not None:
            kinds = {g["access_type"] for g in grants}
            first = ("ALL", "INSERT", "ALTER", "ALTER TABLE", "ALTER UPDATE", "ALTER DELETE", "CREATE", "CREATE DATABASE", "CREATE TABLE",
                     "DROP", "DROP DATABASE", "DROP TABLE", "TRUNCATE", "OPTIMIZE")      # the ones that change data, before the long tail
            writes = sorted((k for k in kinds if re.match(r"INSERT|ALTER|CREATE|DROP|TRUNCATE|OPTIMIZE|ALL$|SYSTEM|KILL|GRANT|ACCESS MANAGEMENT", k)),
                            key=lambda k: (first.index(k) if k in first else len(first), k))
        return {
            "engine": "clickhouse", "version": server["version"],
            "read_only_enforced": applied.get("readonly") in ("1", "2"),
            "read_only_how": f"readonly={applied.get('readonly')} on every request, applied by the server",
            "limits_applied": {k: applied.get(k) for k in ("max_execution_time", "max_rows_to_read", "max_bytes_to_read",
                                                             "max_result_rows", "max_memory_usage", "max_threads", "priority")},
            "limits_refused": list(self.dropped), "transport": [self.tls_mode], "tls": self.tls_mode,
            "system_tables": sorted(visible),
            "catalog": {"tables", "columns", "parts"} <= visible,
            "workload": log is not None,
            "workload_source": "query_log on every replica" if replicas and int(replicas[0]["replicas"]) > 1 and log is not None
                               else "query_log" if log is not None else "not visible",
            "replicas": int(replicas[0]["replicas"]) if replicas else None,
            "uptime_s": self.uptime_s,
            "plans": "not offered: a normalized text is not runnable and EXPLAIN can evaluate subqueries",
            "account_can_write": bool(writes) if writes is not None else None,
            "write_access_kinds": writes[:12] if writes else [],
        }

    # ---- tier A ----------------------------------------------------------
    def catalog(self, databases: list[str] | None = None, max_databases: int = 20) -> dict:
        overview = self.run("ch.catalog.databases")
        wanted = [d for d in (databases or []) if d]
        if not wanted:
            wanted = [self.connection.database] if self.connection.database else [d["database"] for d in overview[:max_databases]]
        tables = self.run("ch.catalog.tables", dbs=wanted)
        columns = self.run("ch.catalog.columns", dbs=wanted)
        parts = {(p["database"], p["table"]): p for p in self.run("ch.catalog.parts", dbs=wanted)}
        indices = self.try_run("ch.catalog.skip_indices", dbs=wanted) or []
        projections = self.try_run("ch.catalog.projections", dbs=wanted) or []
        dictionaries = self.try_run("ch.catalog.dictionaries", dbs=wanted) or []
        by_table: dict[tuple, list[dict]] = {}
        for col in columns:
            by_table.setdefault((col["database"], col["table"]), []).append({
                "name": col["name"], "type": col["type"], "default_kind": col.get("default_kind", ""),
                "in_partition_key": bool(col.get("is_in_partition_key")), "in_sorting_key": bool(col.get("is_in_sorting_key")),
                "in_primary_key": bool(col.get("is_in_primary_key")),
                "compressed_bytes": int(col.get("data_compressed_bytes") or 0), "uncompressed_bytes": int(col.get("data_uncompressed_bytes") or 0),
                "codec": col.get("compression_codec", "")})
        out = []
        for t in tables:
            key = (t["database"], t["name"])
            p = parts.get(key) or {}
            out.append({
                "database": t["database"], "name": t["name"], "engine": t["engine"],
                "create_sql": SECRET_IN_DDL.sub(r"\1 '[HIDDEN]'", self.connection.mask_secret(t.get("create_table_query") or "")),
                "sorting_key": t.get("sorting_key", ""), "partition_key": t.get("partition_key", ""), "primary_key": t.get("primary_key", ""),
                "sampling_key": t.get("sampling_key", ""),
                "rows": int(p.get("rows") or t.get("total_rows") or 0), "bytes_on_disk": int(p.get("bytes_on_disk") or t.get("total_bytes") or 0),
                "uncompressed_bytes": int(p.get("uncompressed_bytes") or 0), "parts": int(p.get("parts") or 0),
                "partitions": int(p.get("partitions") or 0), "min_partition": p.get("min_partition", ""), "max_partition": p.get("max_partition", ""),
                "last_modified": p.get("last_modified", ""), "feeds": t.get("feeds") or [],
                "columns": by_table.get(key, []),
                "skip_indexes": [{k: i[k] for k in ("name", "type", "expr", "granularity")} for i in indices
                                 if (i["database"], i["table"]) == key],
                "projections": [{k: x.get(k, "") for k in ("name", "type", "sorting_key", "query")} for x in projections
                                if (x["database"], x["table"]) == key],
            })
        detail = self.partition_detail(wanted, out)
        return {
            "engine": "clickhouse", "databases_described": wanted, "partition_detail": detail, "notes": list(detail["notes"]),
            "databases": [{"database": d["database"], "tables": int(d["tables"]), "rows": int(d["rows"] or 0), "bytes": int(d["bytes"] or 0)}
                          for d in overview],
            "tables": out,
            "dictionaries": [{"database": d["database"], "name": d["name"], "type": d["type"], "keys": d.get("key_names") or [],
                              "attributes": [{"name": n, "type": ty} for n, ty in zip(d.get("attribute_names") or [], d.get("attribute_types") or [])],
                              "elements": int(d.get("element_count") or 0), "bytes": int(d.get("bytes_allocated") or 0)} for d in dictionaries],
        }

    def partition_detail(self, wanted: list[str], tables: list[dict]) -> dict:
        """Tier A, optional: parts per partition and column sizes per partition, added to each table's entry.

        `partition_parts` {ids, parts, rows, marks} and `partition_columns` {columns, ids, cells}: parallel lists, the
        highest partition id first. A cell is [rows, uncompressed bytes, compressed bytes] over the parts that report
        the column's size, or null where none does (compact parts): not reported, never a width of zero.
        How many partitions per table are asked for is worked out first from the partition counts the catalog already
        holds, so that the rows returned stay within `partition_rows`; what that left out is counted and said."""
        s = self.settings
        info: dict = {"available": False, "notes": []}
        if not s["partition_detail"]:
            info["notes"].append("per-partition detail is switched off (db_pull.partition_detail)")
            return info
        by_key = {(t["database"], t["name"]): t for t in tables}
        known = [t for t in tables if t.get("partitions")]

        def ask(statement_id: str, setting: str, per_partition) -> tuple[list[dict] | None, dict]:
            allowed = with_limits(STATEMENTS[statement_id], s["limits"]).limits.result_rows
            max_rows = max(min(int(s["partition_rows"]), allowed), 1)
            n = _newest_first_cap([(t["partitions"], per_partition(t)) for t in known], int(s[setting]), max_rows)
            said = {"partitions_per_table": n, "asked": int(s[setting]), "max_rows": max_rows}
            if n <= 0:
                info["notes"].append(f"{statement_id} was not sent (db_pull.{setting} is 0)")
                return None, said
            rows = self.try_run(statement_id, dbs=wanted, partitions=n, max_rows=max_rows)
            if rows is None:
                info["notes"].append(f"{statement_id} is not available: {self.last_refusal}")
            elif len(rows) >= max_rows:
                info["notes"].append(f"{statement_id} stopped at {max_rows:,} rows (db_pull.partition_rows): tables late in the "
                                     "alphabet have no per-partition detail")
            return rows, said

        rows, said = ask("ch.catalog.partition_parts", "partitions_per_table", lambda t: 1)
        if rows is not None:
            for r in rows:
                t = by_key.get((r["database"], r["table"]))
                if t is None:
                    continue
                d = t.setdefault("partition_parts", {"ids": [], "parts": [], "rows": [], "marks": []})
                d["ids"].append(str(r["partition_id"]))
                for k in ("parts", "rows", "marks"):
                    d[k].append(int(r[k] or 0))
                # when the partition's parts last changed (unix seconds): a partition nothing writes to or merges any more is
                # closed. Absent in files pulled before these were asked for.
                for k in ("first_modified", "last_modified"):
                    if k in r:
                        d.setdefault(k, []).append(int(r[k]) if r[k] is not None else None)
            cut = [(t, t["partitions"] - len(t["partition_parts"]["ids"])) for t in known
                   if "partition_parts" in t and t["partitions"] > len(t["partition_parts"]["ids"])]
            info["parts"] = {**said, "rows": len(rows), "tables": sum(1 for t in tables if "partition_parts" in t),
                             "tables_cut": len(cut), "partitions_cut": sum(n for _, n in cut)}
            if cut:
                info["notes"].append(f"parts per partition: the {said['partitions_per_table']:,} highest partition ids of each table were kept; "
                                     f"{sum(n for _, n in cut):,} older partitions of {len(cut)} tables were left out")
        rows, said = ask("ch.catalog.partition_columns", "column_partitions_per_table", lambda t: max(len(t.get("columns") or []), 1))
        if rows is not None:
            found: dict[tuple, dict[str, dict[str, list[int]]]] = {}
            for r in rows:
                found.setdefault((r["database"], r["table"]), {}).setdefault(str(r["partition_id"]), {})[r["column"]] = [
                    int(r["rows"] or 0), int(r["uncompressed_bytes"] or 0), int(r["compressed_bytes"] or 0)]
            cut = []
            for key, partitions in found.items():
                t = by_key.get(key)
                if t is None:
                    continue
                seen = {c for cells in partitions.values() for c in cells}
                columns = [c["name"] for c in t.get("columns") or [] if c["name"] in seen] or sorted(seen)
                ids = sorted(partitions, reverse=True)
                t["partition_columns"] = {"columns": columns, "ids": ids, "cells": [[partitions[i].get(c) for c in columns] for i in ids]}
                if t.get("partitions", 0) > len(ids) and len(ids) >= said["partitions_per_table"]:
                    cut.append(t["partitions"] - len(ids))
            unreported = sum(1 for t in known if "partition_columns" not in t and t.get("rows"))
            info["columns"] = {**said, "rows": len(rows), "tables": len(found), "tables_cut": len(cut), "partitions_cut": sum(cut),
                               "tables_not_reported": unreported}
            if cut:
                info["notes"].append(f"column sizes per partition: the {said['partitions_per_table']:,} highest partition ids of each table "
                                     f"were kept; {sum(cut):,} older partitions of {len(cut)} tables were left out")
            if unreported:
                info["notes"].append(f"{unreported} tables report no column sizes per partition (all their parts are compact, or the "
                                     "engine keeps no parts): their widths stay the table's average")
        info["available"] = "parts" in info or "columns" in info
        return info

    # ---- tier B ----------------------------------------------------------
    def spread(self, suffix: str, window: int, top_rows: list[dict], notes: list[str]) -> tuple[dict[str, dict], str]:
        """hash -> the spread of its runs, and the form used ("exact", "tdigest" or "").

        The exact form keeps every run's three values in memory until the group is finished: about 24 bytes a run,
        some 100 with the arrays' growth and the merge of the two threads. The runs of the kept shapes are already
        known from the aggregation that chose them, so the form is decided before anything is sent: exact up to
        `spread_exact_max_runs` runs (a gigabyte at the default, half the statement's memory limit), t-digest above."""
        s = self.settings
        if s["spread"] == "off" or not top_rows:
            return {}, ""
        runs = sum(int(r["executions"]) for r in top_rows)
        form = s["spread"]
        if form == "auto":
            form = "exact" if runs <= int(s["spread_exact_max_runs"]) else "tdigest"
            if form == "tdigest":
                notes.append(f"the spread per shape is approximate (t-digest): the kept shapes ran {runs:,} times, above the "
                             f"{int(s['spread_exact_max_runs']):,} runs the exact form is used for")
        out: dict[str, dict] = {}
        hashes = [r["hash"] for r in top_rows]
        for i in range(0, len(hashes), 400):
            chunk = [int(h) for h in hashes[i:i + 400]]
            rows = self.try_run(f"ch.workload.spread{'' if form == 'exact' else '_tdigest'}{suffix}", from_hours=window, to_hours=0, hashes=chunk)
            if rows is None and form == "exact" and s["spread"] == "auto" and "limit" in self.last_refusal:
                notes.append("the exact spread per shape was stopped by a limit; the approximate form (t-digest) was used")
                form = "tdigest"
                rows = self.try_run(f"ch.workload.spread_tdigest{suffix}", from_hours=window, to_hours=0, hashes=chunk)
            if rows is None:
                notes.append(f"the spread per shape is not available ({self.last_refusal}): runs are described by their mean only"
                             if not out else f"the spread per shape is missing for {len(hashes) - len(out)} shapes ({self.last_refusal})")
                break
            for r in rows:
                q = {k: _quantiles(r.get(f"{k}_q")) for k in ("read_rows", "read_bytes", "result_rows")}
                if all(q.values()):
                    out[r["hash"]] = {"method": form, **q, "no_result_runs": int(r["no_result_runs"] or 0), "no_read_runs": int(r["no_read_runs"] or 0),
                                      # what the runs that returned nothing read, measured (and the others), not estimated from the median
                                      **{k: int(r[k] or 0) for k in EMPTY_KEYS if k in r}}
        return out, (form if out else "")

    def selected(self, suffix: str, hours: float, log_rows: int, top_rows: list[dict], notes: list[str]) -> tuple[dict[str, dict], int]:
        """hash -> parts and marks a run selects on average, for the heaviest shapes, and the hours it was read over.

        ProfileEvents is a map of about a hundred counters a row, and a filter on the shape does not keep the server from
        reading it for every granule that holds one matching row. What bounds the read is the window: the most recent
        hours in which about `selected_max_log_rows` queries finished (the server reads about twice as many log rows: each query
        also has its start row). An average over fewer hours is still an average."""
        s = self.settings
        if not s["selected"] or not top_rows or not s["selected_shapes"] or hours <= 0:
            return {}, 0
        budget = int(s["selected_max_log_rows"])
        span = recent_span(hours, log_rows, budget)
        chosen = [int(r["hash"]) for r in sorted(top_rows, key=lambda r: int(r["by_bytes"]))[:int(s["selected_shapes"])]]
        rows = self.try_run(f"ch.workload.selected{suffix}", from_hours=span, to_hours=0, hashes=chosen)
        if rows is None and "limit" not in self.last_refusal:
            rows = self.try_run(f"ch.workload.selected_arrays{suffix}", from_hours=span, to_hours=0, hashes=chosen)
        if rows is None:
            notes.append(f"parts and marks selected per run are not available ({self.last_refusal})")
            return {}, 0
        # SelectedPartsTotal and SelectedMarksTotal are newer counters (on 24.8 and later): a server that never counts one
        # has it in no run of any shape. Then it is null (not known), never 0, and that is said once.
        known = {k: any(int(r.get(f"counts_{k}") or 0) for r in rows) for k in ("parts_total", "marks_total")}
        for k, event in (("parts_total", "SelectedPartsTotal"), ("marks_total", "SelectedMarksTotal")):
            if rows and not known[k] and any(f"counts_{k}" in r for r in rows):
                notes.append(f"the server's query log does not count {event}: parts and marks chosen from are not known")

        def avg(r: dict, key: str, k: str = "") -> float | None:
            if r.get(key) is None or (k and not known[k]):
                return None
            return round(float(r[key]), 2)

        out = {}
        for r in rows:
            if r.get("selected_parts") is None or r.get("selected_marks") is None:
                continue
            out[r["hash"]] = {"parts_per_run": round(float(r["selected_parts"]), 2), "marks_per_run": round(float(r["selected_marks"]), 2)}
            if "selected_ranges" in r:      # an older file or answer has the first two only
                out[r["hash"]].update({"parts_total_per_run": avg(r, "selected_parts_total", "parts_total"),
                                       "marks_total_per_run": avg(r, "selected_marks_total", "marks_total"),
                                       "ranges_per_run": avg(r, "selected_ranges"), "runs": int(r.get("runs") or 0)})
        if out and not any(v["parts_per_run"] or v["marks_per_run"] for v in out.values()):
            notes.append("the server's query log counts no selected parts or marks: not compared")
            return {}, 0
        if span < hours:
            notes.append(f"parts and marks selected per run are averaged over the last {span} h (about {budget:,} finished queries), for the "
                         f"{len(chosen)} heaviest shapes")
        return out, span

    def labels(self, suffix: str, window: int, top_rows: list[dict], notes: list[str]) -> dict[str, dict[str, object]]:
        """Per shape kept: `tags` [{tag, executions, read_bytes}] (call-site tags in log_comment), `comments` [label, ...] (the
        application's labels as written; local only) and `clients` {clients, agents, interfaces} (local only). Each of the
        three statements is optional and switched by a setting (db_pull.tags, .comments, .clients): a refusal is a note."""
        out: dict[str, dict[str, object]] = {}
        hashes = [r["hash"] for r in top_rows]
        for key, statement in (("tags", "ch.workload.tags"), ("comments", "ch.workload.comments"), ("clients", "ch.workload.clients")):
            if not self.settings.get(key) or not hashes:
                continue
            found: dict[str, object] = {}
            for i in range(0, len(hashes), 400):
                rows = self.try_run(f"{statement}{suffix}", from_hours=window, to_hours=0, hashes=[int(h) for h in hashes[i:i + 400]])
                if rows is None:
                    notes.append(f"{statement} is not available ({self.last_refusal}): no {key} per shape")
                    break
                for r in rows:
                    if key == "tags":
                        tag = str(r.get("tag") or "")
                        if TAG.fullmatch(tag):         # the server already extracted it; checked again before it is kept
                            found.setdefault(r["hash"], []).append({"tag": tag, "executions": int(r["executions"] or 0),
                                                                    "read_bytes": int(r["sum_read_bytes"] or 0)})
                    elif key == "comments":
                        found[r["hash"]] = [self.connection.mask_secret(str(c))[:120] for c in r.get("comments") or [] if c]
                    else:
                        found[r["hash"]] = {k: [str(x)[:80] for x in r.get(k) or [] if x] for k in ("clients", "agents", "interfaces")}
            if found:
                out[key] = found
        return out

    def _batched(self, statement_id: str, hashes: list, chunk: int, notes: list[str], what: str, **params) -> list[dict] | None:
        """One optional per-shape statement, `chunk` shapes a request. None when the first request is refused (a note says so);
        what came back before a later refusal is kept, and the note says how many shapes are missing."""
        rows: list[dict] = []
        for i in range(0, len(hashes), max(chunk, 1)):
            got = self.try_run(statement_id, hashes=[int(h) for h in hashes[i:i + chunk]], **params)
            if got is None:
                notes.append(f"{what} is not available ({self.last_refusal})" if not rows else
                             f"{what} is missing for {len(hashes) - i} shapes ({self.last_refusal})")
                return rows or None
            rows.extend(got)
        return rows

    def _databases(self, top_rows: list[dict]) -> set[str]:
        """The database names this pull has seen: the connection's and the prefixes of the tables the kept shapes read."""
        return {d for d in [self.connection.database, *(str(t).split(".", 1)[0] for r in top_rows for t in r.get("tables") or [] if "." in str(t))] if d}

    def shape_columns(self, suffix: str, window: int, top_rows: list[dict], notes: list[str]) -> dict[str, dict]:
        """hash -> {columns, projections, projection_runs, runs, cut}: the column names read (`table.column`) and the projections
        used (`table.projection`), without their database, at most `columns_per_shape` of each; `cut` when that many came back."""
        s = self.settings
        n = int(s["columns_per_shape"])
        if not s["columns"] or not top_rows or n <= 0:
            return {}
        rows = self._batched(f"ch.workload.columns{suffix}", [r["hash"] for r in top_rows], 400, notes, "columns read per shape",
                             from_hours=window, to_hours=0, columns_per_shape=n)
        dbs = self._databases(top_rows)
        out = {}
        for r in rows or []:
            cols = sorted({short_name(c, dbs) for c in r.get("columns_read") or [] if c})
            projections = sorted({short_name(p, dbs) for p in r.get("projections_used") or [] if p})
            out[r["hash"]] = {"columns": cols, "projections": projections, "projection_runs": int(r.get("projection_runs") or 0),
                              "runs": int(r.get("runs") or 0), **({"cut": True} if len(r.get("columns_read") or []) >= n else {})}
        cut = sum(1 for v in out.values() if v.get("cut"))
        if cut:
            notes.append(f"{cut} shapes read more than {n} distinct columns: {n} of them were kept (db_pull.columns_per_shape)")
        return out

    def repeats(self, suffix: str, hours: float, log_rows: int, top_rows: list[dict], notes: list[str]) -> tuple[dict[str, dict], int]:
        """hash -> {runs, statements, minutes}: runs, distinct full statements (values included; only their number leaves the
        server) and minutes with at least one run, over the most recent hours that hold about `repeats_max_log_rows` finished
        queries (the statement reads every run's text). A limit stops it: tried once more over a quarter of those hours."""
        s = self.settings
        if not s["repeats"] or not top_rows or hours <= 0:
            return {}, 0
        span = recent_span(hours, log_rows, int(s["repeats_max_log_rows"]))
        hashes = [r["hash"] for r in top_rows]
        quiet: list[str] = []
        rows = self._batched(f"ch.workload.repeats{suffix}", hashes, 400, quiet, "runs per distinct statement", from_hours=span, to_hours=0)
        if rows is None and "limit" in self.last_refusal and span > 1:
            span, quiet = max(span // 4, 1), []
            rows = self._batched(f"ch.workload.repeats{suffix}", hashes, 400, quiet, "runs per distinct statement", from_hours=span, to_hours=0)
        notes.extend(quiet)
        if rows is None:
            return {}, 0
        if span < hours:
            notes.append(f"runs per distinct statement are counted over the last {span} h (about {int(s['repeats_max_log_rows']):,} finished "
                         "queries, db_pull.repeats_max_log_rows)")
        return {r["hash"]: {"runs": int(r["runs"] or 0), "statements": int(r["statements"] or 0), "minutes": int(r["minutes"] or 0)}
                for r in rows}, span

    def minutes(self, suffix: str, window: int, top_rows: list[dict], notes: list[str]) -> tuple[dict[str, dict], dict]:
        """hash -> its runs per minute (compact_minutes), for the `minutes_shapes` heaviest shapes, and what was asked.

        A shape has at most one row a minute, so a request of k shapes returns at most k x the window's minutes rows: the
        shapes go out in batches that fit the statement's result rows, and all of them stop at `minutes_max_rows`."""
        s = self.settings
        if not s["minutes"] or not top_rows or not s["minutes_shapes"] or not s["minutes_max_rows"]:
            return {}, {}
        chosen = [r["hash"] for r in sorted(top_rows, key=lambda r: int(r["by_bytes"]))[:int(s["minutes_shapes"])]]
        per_request = with_limits(STATEMENTS[f"ch.workload.minutes{suffix}"], s["limits"]).limits.result_rows
        span_minutes = max(int(window), 1) * 60 + 1          # a window of h hours touches h x 60 + 1 minutes
        chunk = max(1, min(400, per_request // span_minutes))
        left = int(s["minutes_max_rows"])
        found: dict[str, list[tuple[int, int]]] = {}
        sent = 0
        for i in range(0, len(chosen), chunk):
            if left <= 0:
                break
            ask = min(left, per_request)
            rows = self.try_run(f"ch.workload.minutes{suffix}", from_hours=window, to_hours=0, hashes=[int(h) for h in chosen[i:i + chunk]],
                                max_rows=ask)
            if rows is None:
                notes.append(f"runs per minute are not available ({self.last_refusal})" if not found else
                             f"runs per minute are missing for {len(chosen) - i} shapes ({self.last_refusal})")
                break
            sent += 1
            for r in rows:
                found.setdefault(r["hash"], []).append((int(r["minute"]), int(r["runs"] or 0)))
            left -= len(rows)
            if len(rows) >= ask:
                notes.append(f"runs per minute stopped at {int(s['minutes_max_rows']) - left:,} rows (db_pull.minutes_max_rows): the last shape "
                             "of that request is cut, the lighter ones are left out")
                break
        info = {"shapes": len(found), "asked": len(chosen), "rows": int(s["minutes_max_rows"]) - left, "requests": sent, "window_hours": window}
        return {h: compact_minutes(v) for h, v in found.items()}, info

    def inserts(self, suffix: str, window: int, top_rows: list[dict], notes: list[str]) -> list[dict] | None:
        """Per table INSERT statements name: {table, database (local only), inserts, written_rows, written_bytes,
        median_written_rows, total_ms}, the most bytes written first, at most `inserts_tables`."""
        s = self.settings
        if not s["inserts"] or not s["inserts_tables"]:
            return None
        rows = self.try_run(f"ch.workload.inserts{suffix}", from_hours=window, to_hours=0, max_rows=int(s["inserts_tables"]))
        if rows is None:
            notes.append(f"inserts per table are not available ({self.last_refusal})")
            return None
        if len(rows) >= int(s["inserts_tables"]):
            notes.append(f"inserts per table stopped at {len(rows):,} tables (db_pull.inserts_tables): the lightest are left out")
        out = []
        for r in rows:
            database, _, table = str(r["target"]).partition(".")
            database, table = (database, table) if table else ("", database)
            out.append({"table": table, "database": database, "inserts": int(r["inserts"] or 0), "written_rows": int(r["sum_written_rows"] or 0),
                        "written_bytes": int(r["sum_written_bytes"] or 0), "median_written_rows": int(round(float(r["median_written_rows"] or 0))),
                        "total_ms": int(r["total_ms"] or 0)})
        return out

    # ---- the resource profile per shape ----------------------------------------------------------
    def resources(self, suffix: str, window: int, hours: float, log_rows: int, top_rows: list[dict], notes: list[str]) -> tuple[dict, dict]:
        """(hash -> {cpu, memory, duration, threads, spill, disk_read_bytes, network_send_bytes, failures}, top-level facts
        {resources, memory, failures, pressure, capacity, facts}). Each statement is optional and switched by a setting
        (db_pull.memory, .cpu, .failures, .pressure, .capacity); a refusal is a note and its facts are absent ("not in this
        pull"), never zero."""
        s = self.settings
        per: dict[str, dict] = {}
        top: dict = {}
        hashes = [r["hash"] for r in top_rows]
        if s.get("memory") and hashes:
            rows = self._batched(f"ch.workload.memory_peak_threads{suffix}", hashes, 400, [], "peak memory per shape", from_hours=window, to_hours=0)
            kind = "peak"
            if rows is None and "limit" not in self.last_refusal:
                kind = "ever"
                rows = self._batched(f"ch.workload.memory{suffix}", hashes, 400, notes, "peak memory per shape", from_hours=window, to_hours=0)
            for r in rows or []:
                q, d = _floats(r.get("memory_q"), 3), _floats(r.get("duration_q"), 2)
                if q is None or d is None:
                    continue
                per.setdefault(r["hash"], {}).update({
                    "memory": {"q50": int(q[0]), "q95": int(q[1]), "q99": int(q[2]), "max": int(r.get("max_memory") or 0),
                               "byte_ms": float(r.get("memory_byte_ms") or 0), "runs": int(r.get("runs") or 0)},
                    "duration": {"q50": round(d[0], 1), "q95": round(d[1], 1), "max": int(r.get("max_ms") or 0)},
                    "threads": {"avg": round(float(r.get("avg_threads") or 0), 2), "max": int(r.get("max_threads") or 0), "kind": kind}})
            if rows is not None:
                top["memory"] = {"shapes": sum(1 for v in per.values() if "memory" in v), "window_hours": hours, "threads_kind": kind}
        if s.get("cpu") and hashes and hours > 0:
            span = recent_span(hours, log_rows, int(s["resources_max_log_rows"]))
            chosen = [int(r["hash"]) for r in sorted(top_rows, key=lambda r: int(r["by_bytes"]))[:int(s["selected_shapes"])]]
            rows = self.try_run(f"ch.workload.resources{suffix}", from_hours=span, to_hours=0, hashes=chosen)
            form = ""
            if rows is None and "limit" not in self.last_refusal:
                form = "_arrays"
                rows = self.try_run(f"ch.workload.resources_arrays{suffix}", from_hours=span, to_hours=0, hashes=chosen)
            if rows is None:
                notes.append(f"CPU per shape is not available ({self.last_refusal}): not in this pull")
            else:
                counted = any(int(r.get("counts_cpu") or 0) for r in rows)
                os_counted = any(int(r.get("counts_os_cpu") or 0) for r in rows)
                for r in rows:
                    q = _floats(r.get("cpu_us_q"), 2)
                    if q is None:
                        continue
                    per.setdefault(r["hash"], {}).update({
                        "cpu": {"user_us": int(r.get("user_us") or 0), "system_us": int(r.get("system_us") or 0), "q50_us": int(q[0]),
                                "q95_us": int(q[1]), "max_us": int(r.get("max_cpu_us") or 0), "runs": int(r.get("runs") or 0),
                                # a counter the server does not know reads 0 in a Map: `counted` tells 0 from absent
                                "os_cpu_us": int(r.get("os_cpu_us") or 0) if os_counted else None,
                                "cpu_wait_us": int(r.get("cpu_wait_us") or 0) if os_counted else None,
                                "io_wait_us": int(r.get("io_wait_us") or 0) if os_counted else None,
                                "counted": counted, "os_counted": os_counted},
                        "spill": {"runs": int(r.get("spilled_runs") or 0), "bytes": int(r.get("spilled_bytes") or 0)},
                        "disk_read_bytes": int(r.get("disk_read_bytes") or 0) if os_counted else None,
                        "network_send_bytes": int(r.get("network_send_bytes") or 0)})
                totals = self.try_run(f"ch.workload.resource_totals{form}{suffix}", from_hours=span, to_hours=0)
                if totals is None:
                    notes.append(f"the CPU of all queries is not available ({self.last_refusal}): shares of CPU are not stated")
                top["resources"] = {"window_hours": span, "shapes": sum(1 for r in rows if r["hash"] in per and "cpu" in per[r["hash"]]),
                                    "counted": counted, "os_counted": os_counted,
                                    **({"totals": {"by_kind": [{"kind": str(t["kind"]), "runs": int(t["runs"] or 0), "cpu_us": int(t["cpu_us"] or 0),
                                                                "memory_byte_ms": float(t["memory_byte_ms"] or 0),
                                                                "max_memory": int(t["max_memory"] or 0)} for t in totals]}}
                                       if totals is not None else {})}
                if not counted and rows:
                    notes.append("the server's query log counts no CPU time (UserTimeMicroseconds): CPU is not in this pull")
                if span < hours:
                    notes.append(f"CPU per shape is summed over the last {span} h (about {int(s['resources_max_log_rows']):,} finished queries, "
                                 "db_pull.resources_max_log_rows); per-day figures are scaled from it")
        if s.get("failures"):
            rows = self.try_run(f"ch.workload.failures{suffix}", from_hours=window, to_hours=0, max_rows=int(s["failures_shapes"]))
            if rows is None:
                notes.append(f"failed runs per shape are not available ({self.last_refusal}): not in this pull")
            else:
                known = set(hashes)
                other = {"shapes": 0, "runs": 0, "memory_limit": 0, "timeout": 0}
                for r in rows:
                    got = {"runs": int(r["failed_runs"] or 0), "memory_limit": int(r["memory_limit_runs"] or 0),
                           "timeout": int(r["timeout_runs"] or 0), "max_memory": int(r["max_memory_failed"] or 0)}
                    if r["hash"] in known:
                        per.setdefault(r["hash"], {})["failures"] = got
                    else:          # a shape not kept: counted, never fetched or matched
                        other["shapes"] += 1
                        for k in ("runs", "memory_limit", "timeout"):
                            other[k] += got[k]
                top["failures"] = {"window_hours": hours, "shapes": sum(1 for v in per.values() if "failures" in v), "other_shapes": other,
                                   **({"cut": True} if len(rows) >= int(s["failures_shapes"]) else {})}
        if s.get("pressure"):
            rows = self.try_run(f"ch.workload.pressure{suffix}", from_hours=window, to_hours=0)
            r = rows[0] if rows else None
            running, held = (_floats(r.get("running_q"), 2), _floats(r.get("held_bytes_q"), 2)) if r else (None, None)
            if rows is None:
                notes.append(f"how much runs at once is not available ({self.last_refusal})")
            elif r is not None and running is not None and held is not None and int(r.get("minutes") or 0):
                top["pressure"] = {"minutes": int(r.get("minutes") or 0), "running_q50": round(running[0], 2), "running_q95": round(running[1], 2),
                                   "running_max": round(float(r.get("max_running") or 0), 2), "held_bytes_q50": int(held[0]),
                                   "held_bytes_q95": int(held[1]), "held_bytes_max": int(float(r.get("max_held_bytes") or 0)),
                                   "window_hours": hours}
        if s.get("capacity"):
            rows = self.try_run("ch.check.capacity")
            if rows is None:
                notes.append(f"the server's memory limit and cores are not available ({self.last_refusal}): the limit is not compared")
            else:
                top["capacity"] = capacity_of(rows)
        top["facts"] = {"cpu": "profile_events" if (top.get("resources") or {}).get("counted") else "none",
                        "memory": "query_log" if "memory" in top else "none",
                        "io_wait": bool((top.get("resources") or {}).get("os_counted"))}
        return per, top

    def workload(self, *, hours: int = 24, top: int = 500, max_queries: int = 20_000_000, all_replicas: bool | None = None) -> dict:
        """The query log aggregated by normalized query hash over a bounded window, heaviest first.

        The window shrinks until it holds at most `max_queries` finished queries, so the aggregation's cost is
        bounded before it runs. Text comes back only as the server's own normalized form, one per shape."""
        if all_replicas is None:
            replicas = self.try_run("ch.check.replicas")
            self.cluster_readable = replicas is not None
            all_replicas = bool(replicas and int(replicas[0]["replicas"]) > 1)
        suffix = ".all_replicas" if all_replicas else ""
        window, volume = hours, None
        notes: list[str] = []
        while True:
            try:
                volume = self.run(f"ch.workload.volume{suffix}", from_hours=window, to_hours=0)[0]
            except Refused as e:
                if suffix and re.search(r"ACCESS_DENIED|Not enough privileges|UNKNOWN|CLUSTER", str(e)):
                    notes.append("the query log could be read from one replica only")
                    suffix = ""
                    continue
                if window > 1 and re.search(r"TOO_MANY_ROWS|TOO_MANY_BYTES|TIMEOUT_EXCEEDED|Limit for", str(e)):
                    window = max(window // 4, 1)
                    continue
                raise
            if int(volume["queries"]) <= max_queries or window <= 1:
                break
            # shrink in proportion, with a margin
            window = max(int(window * max_queries / int(volume["queries"]) * 0.8), 1)
        if window != hours:
            notes.append(f"window reduced from {hours} h to {window} h to stay within {max_queries:,} log rows")
        from .match import covered_hours
        span = covered_hours({"window_hours": window, "first_seen": str(volume["first_seen"]), "last_seen": str(volume["last_seen"])})
        if not suffix and span and span < window * 0.95 and getattr(self, "cluster_readable", True):
            # The log of the replica this connection reached holds less than the window (24 h asked, 1 h back on a ClickHouse
            # Cloud service): each replica keeps its own query_log, and a replica started recently holds only what it ran
            # since. The replica check can see one replica where several serve; the log of every replica is asked as well and
            # kept when it holds more.
            wide = self.try_run("ch.workload.volume.all_replicas", from_hours=window, to_hours=0)
            if wide and int(wide[0]["queries"]) > int(volume["queries"]) and str(wide[0]["first_seen"]) < str(volume["first_seen"]):
                notes.append(f"this replica's query log held {span} h of the {window} h; the log of every replica holds more and was read")
                suffix, volume = ".all_replicas", wide[0]
            else:
                started = getattr(self, "uptime_s", None)
                if started is not None and started < window * 3600:
                    notes.append(f"the server started {started / 3600:.1f} h ago and its query log begins then: {span} h of the "
                                 f"{window} h asked; earlier pulls are kept in db_snapshots/ so shapes accumulate across pulls")
                else:
                    notes.append(f"the query log begins at {volume['first_seen']}: {span} h of the {window} h asked (the server keeps "
                                 "its log shorter, or it was cleared); earlier pulls are kept in db_snapshots/ so shapes accumulate")
        kinds = self.run(f"ch.workload.kinds{suffix}", from_hours=window, to_hours=0)
        top_rows = self.run(f"ch.workload.top{suffix}", from_hours=window, to_hours=0, top=top)
        texts: dict[str, dict] = {}
        missing = [r["hash"] for r in top_rows]
        for span in sorted({min(1, window), min(6, window), min(24, window), window}):
            if not missing:
                break
            for i in range(0, len(missing), 400):
                try:
                    for row in self.run(f"ch.workload.texts{suffix}", from_hours=span, to_hours=0, hashes=[int(h) for h in missing[i:i + 400]],
                                        text_chars=int(self.settings["text_max_chars"])):
                        texts[row["hash"]] = row
                except Refused as e:
                    notes.append(f"query texts for a {span} h window were refused by a limit")
                    if not re.search(r"TOO_MANY|TIMEOUT|Limit for|MEMORY", str(e)):
                        raise
            missing = [h for h in missing if h not in texts]
        if missing:
            notes.append(f"{len(missing)} shapes have no text (not found within the limits)")
        select = next((k for k in kinds if k["kind"] == "Select"), None) or {}
        covered = covered_hours({"window_hours": window, "first_seen": str(volume["first_seen"]), "last_seen": str(volume["last_seen"])})
        spreads, spread_form = self.spread(suffix, window, top_rows, notes)
        selections, selected_hours = self.selected(suffix, min(float(covered or window), window), int(volume["queries"]), top_rows, notes)
        labels = self.labels(suffix, window, top_rows, notes)
        columns = self.shape_columns(suffix, window, top_rows, notes)
        repeats, repeats_hours = self.repeats(suffix, min(float(covered or window), window), int(volume["queries"]), top_rows, notes)
        per_minute, minutes_info = self.minutes(suffix, window, top_rows, notes)
        inserts = self.inserts(suffix, window, top_rows, notes)
        resources, resource_facts = self.resources(suffix, window, min(float(covered or window), window), int(volume["queries"]), top_rows, notes)
        limit = int(self.settings["text_max_chars"])
        queries = []
        own = [r["hash"] for r in top_rows if OWN_STATEMENT.search((texts.get(r["hash"]) or {}).get("text") or "")]
        if own:
            # CodeCop's own locality statements (an earlier `codecop db pull --locality`) read the user's tables: not workload
            notes.append(f"{len(own)} shapes of CodeCop's own locality statements were left out")
            top_rows = [r for r in top_rows if r["hash"] not in set(own)]
        for r in top_rows:
            t = texts.get(r["hash"]) or {}
            queries.append({
                **({"spread": spreads[r["hash"]]} if r["hash"] in spreads else {}),
                **({"selected": selections[r["hash"]]} if r["hash"] in selections else {}),
                **({"columns": columns[r["hash"]]} if r["hash"] in columns else {}),
                **({"repeats": repeats[r["hash"]]} if r["hash"] in repeats else {}),
                **({"minutes": per_minute[r["hash"]]} if r["hash"] in per_minute else {}),
                **{k: v[r["hash"]] for k, v in labels.items() if r["hash"] in v},
                # cpu, memory, duration, threads, spill, failures, disk_read_bytes, network_send_bytes (resources); absent when not pulled
                **resources.get(r["hash"], {}),
                "hash": r["hash"], "kind": "select", "executions": int(r["executions"]), "total_ms": int(r["total_ms"]),
                "avg_ms": float(r["avg_ms"]), "p95_ms": float(r["p95_ms"]), "read_rows": int(r["sum_read_rows"]), "read_bytes": int(r["sum_read_bytes"]),
                "max_read_bytes": int(r["max_read_bytes"]), "result_rows": int(r["sum_result_rows"]),
                "result_bytes": int(r["sum_result_bytes"]) if r.get("sum_result_bytes") is not None else None, "max_memory": int(r["max_memory"]),
                "avg_memory": int(float(r["avg_memory"])), "users": int(r["users"]), "tables": r.get("tables") or [],
                "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                "rank_by_bytes": int(r["by_bytes"]), "rank_by_executions": int(r["by_executions"]), "rank_by_time": int(r["by_time"]),
                # cut when the normalized text reached the limit (the raw length counts literals the normalized text has not)
                "text": self.connection.mask_secret(t.get("text", "")), "text_truncated": len(t.get("text") or "") >= limit,
                "raw_length": int(t.get("length") or 0),
                # the text carries `SETTINGS log_comment = ?`: the code labels this statement (the value is masked by the server)
                **({"labelled_in_text": True} if re.search(r"log_comment\s*=", t.get("text") or "", re.I) else {}),
            })
        if covered != window:
            notes.append(f"the log holds {covered} h of the {window} h asked for; per-day figures are scaled from {covered} h")
        return {
            "engine": "clickhouse", "source": "system.query_log" + (" on every replica" if suffix else ""),
            "window_hours": covered, "window_requested_hours": hours, "first_seen": str(volume["first_seen"]), "last_seen": str(volume["last_seen"]),
            "log_rows": int(volume["queries"]), "top": top, "notes": notes, "text_max_chars": limit,
            "labels": {k: len(v) for k, v in labels.items()},
            # which of the optional per-shape statements answered: the quantile form, and the hours parts and marks were averaged over
            "spread": {"method": spread_form, "shapes": len(spreads)}, "selected": {"window_hours": selected_hours, "shapes": len(selections)},
            # the optional per-shape statements added later: absent from files pulled before them
            "columns": {"shapes": len(columns), "per_shape": int(self.settings["columns_per_shape"])},
            "repeats": {"window_hours": repeats_hours, "shapes": len(repeats)},
            "minutes": minutes_info,
            **({"inserts": inserts} if inserts is not None else {}),
            # resources {window_hours, shapes, totals}, memory, failures, pressure, capacity, facts
            **resource_facts,
            "totals": {"select": {"executions": int(select.get("executions") or 0), "shapes": int(select.get("shapes") or 0),
                                  "read_rows": int(select.get("sum_read_rows") or 0), "read_bytes": int(select.get("sum_read_bytes") or 0),
                                  "total_ms": int(select.get("total_ms") or 0)},
                       "by_kind": [{"kind": k["kind"], "executions": int(k["executions"]), "shapes": int(k["shapes"]),
                                    "read_rows": int(k["sum_read_rows"]), "read_bytes": int(k["sum_read_bytes"]), "total_ms": int(k["total_ms"]),
                                    "written_rows": int(k["sum_written_rows"])} for k in kinds]},
            "queries": queries,
        }

    def plans(self, workload: dict, limit: int = 0) -> dict:
        return {"engine": "clickhouse", "available": False, "plans": [],
                "reason": "No statement derived from the workload is sent to ClickHouse: a normalized text is not runnable, and EXPLAIN "
                          "can evaluate scalar subqueries."}
