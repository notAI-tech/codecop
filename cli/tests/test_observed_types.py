"""A `?` whose type the first version could not decide (`value_type_open`), decided from more of the statement: the
function it is passed to, a sibling value, the alias it is compared with, a column the statement reads as a time.
The gate stays as it was: the filled statement, normalized again, must be the observed shape; and what nothing types
stays open."""

from datetime import datetime, timezone

from codecop import observed

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
COLUMNS = {"tenant": "UUID", "member": "UUID", "received_time": "DateTime64(3)", "event_time": "UInt64", "source_type": "Nullable(String)",
           "source_id": "Nullable(String)", "order_ref": "String", "cart_id": "String", "time": "DateTime64(3)", "data": "String",
           "_version": "UInt64", "started_at": "DateTime64(6)", "kind": "Enum8('click' = 1, 'view' = 2)", "event_id": "String"}


def filled(text: str, code: str = "«the statement is assembled at run time»"):
    built = observed.runnable(text, [code], COLUMNS)
    values, notes = observed.choose_values(built["params"], COLUMNS, "O-001", now=NOW, window_hours=24)
    return built, values, notes, observed.gate(built["sql"], text, ["t"])


def test_a_time_the_code_shifts_before_it_bounds_a_column_starts_the_window():
    text = "SELECT count() FROM t WHERE started_at >= parseDateTime64BestEffort(?..) AND started_at < addDays(parseDateTime64BestEffort(?..), ?)"
    built, values, _, gate = filled(text)
    assert gate["ok"] and not built["open"]
    assert "addDays(parseDateTime64BestEffort({p_started_at_2:String}, 6, 'UTC'), {p_adddays:Int64})" in built["sql"]
    assert values["p_started_at"] == values["p_started_at_2"] == "2026-11-27 12:00:00" and values["p_adddays"] == 1, \
        "[start, start + 1 day): the window, not two days"


def test_conversions_time_zones_and_a_number_column_read_as_milliseconds():
    text = ("SELECT count() FROM t WHERE (tenant = toUUID(?)) AND (received_time >= fromUnixTimestamp64Milli(_CAST(?..), ?)) "
            "AND (event_time >= toUInt64(_CAST(?..))) AND (event_time < toUInt64(_CAST(?..))) "
            "AND (toDate(fromUnixTimestamp64Milli(toInt64(event_time), ?)) IN _CAST([?], ?))")
    built, values, notes, gate = filled(text)
    assert gate["ok"] and not built["open"], built["open"]
    assert built["sql"].count("'UTC'") == 2, "a time zone the log does not keep runs as UTC"
    assert built["epoch_columns"] == {"event_time": "ms"}
    tenant = next(v for k, v in values.items() if k.startswith("p_tenant"))
    assert len(tenant) == 36 and tenant.count("-") == 4, "a UUID column takes a UUID, not 'tenant-o001'"
    lo = values["p_event_time"]
    hi = values["p_event_time_2"]
    assert (lo, hi) == (int(datetime(2026, 11, 27, 12, tzinfo=timezone.utc).timestamp() * 1000), int(NOW.timestamp() * 1000)), \
        "a range on a number column the statement reads as milliseconds is a time range, not [7, 7)"
    day = next(v for k, v in values.items() if k not in ("p_event_time", "p_event_time_2", "p_received_time") and k != next(
        k for k in values if k.startswith("p_tenant")))
    assert day == "2026-11-28", "toDate(...) IN ? takes a date of the window, not the number column's 7"


def test_a_value_takes_its_siblings_type_and_an_alias_takes_its_expressions():
    text = ("WITH r AS (SELECT event_id, argMax(multiIf(order_ref != ?, concat(?, order_ref), cart_id != ?, "
            "concat(?, cart_id), ?), _version) AS thread_key, argMax(time, _version) AS seen_last FROM t "
            "WHERE (coalesce(source_type, ?) IN (?..)) AND notEmpty(ifNull(source_id, ?)) GROUP BY event_id "
            "HAVING (seen_last >= fromUnixTimestamp64Milli(?)) AND (seen_last < fromUnixTimestamp64Milli(?)) AND (thread_key != ?)) "
            "SELECT count() FROM r")
    built, values, _, gate = filled(text)
    assert gate["ok"] and not built["open"], built["open"]
    assert "{p_coalesce:String}" in built["sql"] and "{p_ifnull:String}" in built["sql"] and "{p_thread_key:String}" in built["sql"]
    bounds = [values["p_seen_last"], values["p_seen_last_2"]]
    assert len(bounds) == 2 and bounds[0] < bounds[1], "HAVING seen_last >= a AND seen_last < b: a window, not [start, start)"


def test_what_nothing_types_stays_open_and_the_gate_refuses_it():
    # a type name joined into `?..`: JSONExtract's last argument decides what it returns
    text = "SELECT argMax(ifNull(JSONExtract(data, ?..), false), _version) AS flag FROM t WHERE event_id = ?"
    built, _, _, gate = filled(text)
    assert built["open"] and gate["reason"] == "value_type_open"
    # a column wrapped by a function nothing says the result of: the column's type would be a guess
    text = "SELECT count() FROM t WHERE someUdf(order_ref) = ?"
    built, _, _, gate = filled(text)
    assert built["open"] and gate["reason"] == "value_type_open"
    # an Enum column takes one of its names
    built, values, _, gate = filled("SELECT count() FROM t WHERE kind = ?")
    assert gate["ok"] and values["p_kind"] == "click"
