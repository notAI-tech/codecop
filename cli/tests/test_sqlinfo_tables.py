from codecop.sqlinfo import fallback_tables


def test_fallback_skips_ctes_functions_comments_and_strings():
    sql = """
    -- one row per hit, selected from the request
    WITH RECURSIVE picked (a, b) AS MATERIALIZED (SELECT 1 FROM events e), tgt AS (SELECT * FROM picked)
    SELECT x FROM tgt JOIN jsonb_to_recordset(@{rows}) r ON true CROSS JOIN app.users u
    WHERE note = 'selected from multiple values' AND a IS NOT DISTINCT FROM ROW(1) AND extract(epoch FROM ts) > 0
      AND (SELECT min(v) FROM min(q)) IS NULL
    """
    tables, ctes = fallback_tables(sql)
    assert tables == ["events", "app.users"]
    assert ctes == ["picked", "tgt"]


def test_fallback_keeps_write_targets_and_run_time_names():
    tables, _ = fallback_tables("INSERT INTO «c.Set['Done']» (tenant_id, hour) SELECT a, b FROM src_hours; CREATE TABLE public.parts (id INTEGER)")
    assert tables == ["«c.Set['Done']»", "src_hours", "public.parts"]
