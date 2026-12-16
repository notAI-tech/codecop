from codecop import loopschema, rank


def test_bracketed_sqlite_ddl_produces_profiles():
    ddl = """CREATE TABLE [accounts] ([id] INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS [main].[invoice] (
        [id] INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
        [account_id] INTEGER NOT NULL REFERENCES [accounts]([id]),
        [index] VARCHAR(255) NOT NULL DEFAULT 'a,b',
        [gross] DECIMAL(10, 2),
        UNIQUE ([account_id], [index])
    );"""
    end, columns = rank._columns(ddl, "invoice")
    assert ddl[end:] == ");"
    assert list(columns) == ["id", "account_id", "index", "gross"]
    profile = loopschema.schema_profile({"name": "invoice", "create_sql": ddl}, {}, "sqlite", loopschema.DEFAULTS)
    assert [c["name"] for c in profile["columns"]] == list(columns)
    assert profile["columns"][0]["kind"] == "unique"


def test_quoted_column_delimiters_stay_inside_identifier():
    ddl = """CREATE TABLE [dbo].[line items] ([label, display] TEXT, [rate (%)] INTEGER, [check] BOOL,
               [size] DECIMAL(10, 2), [units] TEXT DEFAULT 'x,y)', PRIMARY KEY ([label, display]));"""
    end, columns = rank._columns(ddl, "[line items]")
    assert ddl[end:] == ");"
    assert list(columns) == ["label, display", "rate (%)", "check", "size", "units"]
