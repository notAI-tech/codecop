"""`codecop db grant-script`: the script must grant what the allowlisted statements read, no more, and work on a real server.

The sandbox tests create the account with the printed script on a local container, run `codecop db check` and `codecop db pull`
as that account, and then try writes with the client's own read-only switched off: the missing privileges must refuse them.
"""

import base64
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pytest
from codecop.engines.base import remove_sandbox, sandbox_run_args
from typer.testing import CliRunner

from codecop import cli, grantscript, realdb
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError
from codecop.realdb import Statement
from codecop.realdb import clickhouse as rch
from codecop.realdb import postgres as rpg

PASSWORD = "Pw-" + uuid.uuid4().hex[:10]


def statements_of(script: str) -> list[str]:
    """The statements of a printed script, without its comment lines."""
    kept = "\n".join(line.split("  --")[0] for line in script.splitlines() if not line.startswith("--") and not line.startswith("\\"))
    return [s.strip() for s in kept.split(";") if s.strip()]


# ---- the grants follow the statements -------------------------------------

def test_every_system_table_a_clickhouse_statement_reads_is_granted():
    script = grantscript.clickhouse_script("codecop_reader", ["app"])
    granted = set(re.findall(r"^GRANT SELECT ON system\.(\w+) TO codecop_reader;$", script, re.M))
    # found here independently of grantscript's own parsing: every `system.<name>` that follows FROM, JOIN or a table function's comma
    read = set()
    for s in rch.STATEMENTS.values():
        if s.tier in ("check", "A", "B"):
            read |= set(re.findall(r"(?:FROM|JOIN|,)\s*system\.(\w+)", s.sql))
    assert read, "the statement table moved: this test no longer sees what is read"
    assert read <= granted, f"a statement reads system.{sorted(read - granted)} and the grant script does not grant it"
    assert granted <= read, f"the script grants system.{sorted(granted - read)}, which no statement reads"
    assert any("clusterAllReplicas(" in s.sql for s in rch.STATEMENTS.values()) and "GRANT READ ON REMOTE TO codecop_reader;" in script
    # the profile's limits are the largest any statement asks for, so no allowlisted statement is cut short by it
    need = grantscript.clickhouse_needs()
    for s in rch.STATEMENTS.values():
        assert s.limits.seconds <= need["limits"]["seconds"] and s.limits.rows_to_read <= need["limits"]["rows_to_read"]
    assert f"max_execution_time = {need['limits']['seconds']} MAX {need['limits']['seconds']}" in script


def test_a_new_statement_changes_the_script_or_fails(monkeypatch):
    # ClickHouse: a statement that starts reading another system table gets its grant without anyone editing the script
    extra = Statement("ch.catalog.replicas", "A", "SELECT database, table FROM system.replicas WHERE database IN ({dbs:Array(String)})", "x")
    monkeypatch.setitem(rch.STATEMENTS, extra.id, extra)
    assert "GRANT SELECT ON system.replicas TO codecop_reader;" in grantscript.clickhouse_script()
    # PostgreSQL has no grant per catalog table, so each relation read is classified by hand; an unclassified one must stop the script
    assert not grantscript.postgres_needs()["unknown"], "a PostgreSQL statement reads a relation grantscript.PG_READS does not classify"
    monkeypatch.setitem(rpg.STATEMENTS, "pg.catalog.shadow", Statement("pg.catalog.shadow", "A", "SELECT usename FROM pg_shadow", "x"))
    assert grantscript.postgres_needs()["unknown"] == ["pg_shadow"]
    with pytest.raises(grantscript.GrantError, match="pg_shadow"):
        grantscript.postgres_script()


def test_postgres_relations_are_all_classified():
    need = grantscript.postgres_needs()
    read = set()
    for s in rpg.STATEMENTS.values():
        read |= {r.lower() for r in re.findall(r"(?:FROM|JOIN)\s+(pg_\w+)", s.sql)}
    assert read and read <= set(grantscript.PG_READS) and set(need["relations"]) == read
    script = grantscript.postgres_script("codecop_reader", ["appdb"], ["app"])
    assert "pg_stat_statements" in read and "GRANT pg_read_all_stats TO codecop_reader;" in script and "GRANT pg_monitor" not in script
    assert "pg_stats" in read and 'GRANT SELECT ON ALL TABLES IN SCHEMA "app" TO codecop_reader;' in script
    assert "-- Tier B. pg_read_all_stats, not pg_monitor:" in script, "the script says why this role and not the wider one"


def test_sampling_is_off_unless_asked_and_nothing_else_is_granted():
    ch = grantscript.clickhouse_script("r", ["app", "logs"])
    assert "GRANT SELECT ON `app`.*" not in ch and "GRANT SHOW DATABASES, SHOW TABLES, SHOW COLUMNS, SHOW DICTIONARIES ON `logs`.* TO r;" in ch
    assert "GRANT SELECT ON `app`.* TO r;" in grantscript.clickhouse_script("r", ["app"], sample=True)
    for stmt in statements_of(ch):
        assert re.match(r"(CREATE SETTINGS PROFILE IF NOT EXISTS|CREATE USER IF NOT EXISTS|GRANT (SHOW|SELECT ON system\.|READ ON REMOTE))", stmt), stmt
        assert not re.search(r"\b(INSERT|ALTER|DROP|TRUNCATE|ALL|CREATE TABLE|SYSTEM|ACCESS MANAGEMENT)\b", stmt.split("PROFILE")[0].replace("CREATE USER", "")), stmt
    assert "readonly = 2" in ch and "READ ON REMOTE" not in grantscript.clickhouse_script("r", cluster=False)
    assert "SETTINGS PROFILE" not in grantscript.clickhouse_script("r", profile=False)
    assert "ON CLUSTER main" in grantscript.clickhouse_script("r", on_cluster="main") and "ON *.* TO r;" in grantscript.clickhouse_script("r")
    pg = grantscript.postgres_script("r", ["appdb"], ["app"])
    assert "GRANT USAGE ON SCHEMA" not in pg, "without sampling the account gets no way to reach the rows of a schema"
    assert 'GRANT USAGE ON SCHEMA "app" TO r;' in grantscript.postgres_script("r", ["appdb"], ["app"], sample=True)
    for stmt in statements_of(pg):
        assert re.match(r"(CREATE ROLE r LOGIN|ALTER ROLE r SET|GRANT pg_read_all_stats|GRANT CONNECT ON DATABASE|GRANT SELECT ON ALL TABLES|"
                        r"ALTER DEFAULT PRIVILEGES IN SCHEMA \"app\" GRANT SELECT)", stmt), stmt
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS" in pg and "default_transaction_read_only = on" in pg


def test_the_command_only_prints(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("grant-script must not connect to anything")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr(realdb, "open_reader", no_network)
    monkeypatch.setattr(realdb, "load_connections", no_network)
    for engine in ("clickhouse", "postgres"):
        out = CliRunner().invoke(cli.app, ["db", "grant-script", "--engine", engine, "--account", "svc_codecop", "--database", "app"])
        assert out.exit_code == 0, out.output
        assert out.output == grantscript.script(engine, account="svc_codecop", databases=["app"]), "the output is the script, byte for byte"
        assert out.output.count(grantscript.PLACEHOLDER) >= 2 and "svc_codecop" in out.output and "nothing was connected to or run" in out.output
    # a name that could carry SQL is refused, not quoted
    for bad in (["--account", "x; DROP USER y"], ["--database", "a`b"], ["--engine", "mysql"]):
        args = ["db", "grant-script"] + (["--engine", "clickhouse"] if "--engine" not in bad else []) + bad
        refused = CliRunner().invoke(cli.app, args)
        assert refused.exit_code == 2 and "CREATE" not in refused.output, refused.output


def test_check_points_at_the_script_only_for_an_account_that_can_write():
    conn = realdb.Connection("clickhouse", "clickhouse", "h", 1, "u", realdb.Secret("p"))
    pg = realdb.Connection("postgres", "postgres", "h", 1, "u", realdb.Secret("p"))
    assert grantscript.hint([(conn, {"account_can_write": False}, ""), (pg, None, "down")]) == ""
    line = grantscript.hint([(conn, {"account_can_write": True}, ""), (pg, {"account_can_write": True}, "")])
    assert "codecop db grant-script --engine clickhouse" in line and "--engine postgres" in line and "\n" not in line


# ---- on real servers -------------------------------------------------------

def runtime_or_skip() -> str:
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


def as_account(port: int, user: str, sql: str) -> str:
    """One statement over HTTP as the account, with no `readonly` on the request: only the server's own rules apply."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", data=sql.encode(), method="POST",
                                 headers={"Authorization": "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return "OK " + r.read().decode().strip()
    except urllib.error.HTTPError as e:
        return e.read().decode()


@pytest.mark.sandbox
def test_clickhouse_script_makes_an_account_that_can_pull_and_cannot_write(tmp_path):
    runtime_or_skip()
    from codecop.engines.clickhouse import ClickHouseSandbox

    with ClickHouseSandbox("25.8") as sb:
        sb.execute("CREATE DATABASE app")
        sb.execute("CREATE DATABASE other")
        sb.execute("CREATE TABLE app.events (tenant String, ts DateTime, kind LowCardinality(String), payload String, "
                   "INDEX by_kind kind TYPE set(10) GRANULARITY 4) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts)")
        sb.execute("CREATE TABLE other.secret (id UInt32) ENGINE = MergeTree ORDER BY id")
        sb.execute("INSERT INTO app.events SELECT concat('t', toString(number % 50)), toDateTime('2026-11-01 00:00:00') + number, "
                   "if(number % 3 = 0, 'a', 'b'), toString(number) FROM numbers(50000)")
        for i in range(12):
            sb.execute(f"SELECT kind, count() FROM app.events WHERE tenant = 't{i}' GROUP BY kind")
        sb.execute("SYSTEM FLUSH LOGS")
        time.sleep(1.2)                 # the workload window ends before the current second
        sb.execute(f"CREATE USER admin IDENTIFIED WITH sha256_password BY '{PASSWORD}'")
        sb.execute("GRANT SELECT, INSERT, ALTER, CREATE TABLE, DROP TABLE, SHOW ON *.* TO admin")      # like an application account
        accounts = {"codecop_reader": {}, "codecop_bare": {"profile": False, "cluster": False}, "codecop_sampler": {"sample": True}}
        for account, options in accounts.items():
            for stmt in statements_of(grantscript.clickhouse_script(account, ["app"], **options)):
                sb.execute(stmt.replace(grantscript.PLACEHOLDER, PASSWORD))

        def run(command: str, account: str, *extra: str):
            env = tmp_path / f"{account}.env"
            env.write_text(f"CH_HOST=127.0.0.1\nCH_PORT={sb.port}\nCH_USERNAME={account}\nCH_PASSWORD={PASSWORD}\nCLICKHOUSE_DATABASE=app\n")
            out = tmp_path / f"out-{account}"
            done = CliRunner().invoke(cli.app, ["db", command, str(tmp_path), "--env-file", str(env), "--out", str(out), *extra], env={"COLUMNS": "250"})
            assert done.exit_code == 0, done.output
            return done.output, out

        # the application's account can write: check says so and points at the command, in one line
        checked, _ = run("check", "admin")
        hints = [line for line in checked.splitlines() if "grant-script" in line]
        assert len(hints) == 1 and "codecop db grant-script --engine clickhouse" in hints[0]

        for account, options in accounts.items():
            checked, _ = run("check", account)
            assert "grant-script" not in checked, "an account that cannot write is not told to make one"
            pulled, out = run("pull", account, "--top", "50", *(["--sample"] if options.get("sample") else []))
            catalog = json.loads((out / "db_catalog.json").read_text())["connections"]["clickhouse"]
            cap = catalog["capabilities"]
            assert cap["read_only_enforced"] and cap["catalog"] and cap["workload"] and cap["account_can_write"] is False, cap
            assert [t["name"] for t in catalog["tables"]] == ["events"] and [d["database"] for d in catalog["databases"]] == ["app"]
            events = catalog["tables"][0]
            assert events["rows"] == 50_000 and events["parts"] >= 1 and len(events["columns"]) == 4 and events["skip_indexes"][0]["name"] == "by_kind"
            assert "ORDER BY (tenant, ts)" in events["create_sql"], "the definition is visible without any SELECT on the table"
            work = json.loads((out / "db_workload.json").read_text())["connections"]["clickhouse"]
            assert any("GROUP BY kind" in q["text"] and q["executions"] == 12 for q in work["queries"]), "tier B: the aggregated query log"
            audit = [json.loads(line) for line in (out / "db_audit.jsonl").read_text().splitlines()]
            refused = {a["id"] for a in audit if not a["ok"]}
            assert refused <= ({"ch.check.replicas"} if options.get("cluster") is False else set()), refused
            assert PASSWORD not in pulled and PASSWORD not in (out / "db_audit.jsonl").read_text()
            if options.get("sample"):
                sampled = json.loads((out / "db_sample.json").read_text())["connections"]["clickhouse"]["tables"][0]
                assert sampled["ok"] and sampled["sampled_rows"] > 0
            else:
                assert not (out / "db_sample.json").exists()

            # writes go straight to the server with no readonly on the request: the missing privileges refuse them
            for sql in ("INSERT INTO app.events (tenant) VALUES ('x')", "ALTER TABLE app.events DELETE WHERE 1", "DROP TABLE app.events",
                        "CREATE TABLE app.z (a Int8) ENGINE = Memory", "TRUNCATE TABLE app.events", "OPTIMIZE TABLE app.events FINAL",
                        "SYSTEM FLUSH LOGS", "CREATE TEMPORARY TABLE z (a Int8)", "SELECT count() FROM other.secret", "SELECT count() FROM system.users",
                        "GRANT SELECT ON app.* TO admin", "CREATE USER x IDENTIFIED WITH no_password"):
                answer = as_account(sb.port, account, sql)
                assert "ACCESS_DENIED" in answer and "Not enough privileges" in answer, (account, sql, answer[:200])
            data = as_account(sb.port, account, "SELECT count() FROM app.events")
            assert (data == "OK 50000") if options.get("sample") else "ACCESS_DENIED" in data, "table data is readable only with --sample"
            assert as_account(sb.port, account, "SELECT name FROM system.tables WHERE database = 'other'").strip() == "OK", "other databases are not even listed"
            if options.get("profile", True):
                assert "READONLY" in as_account(sb.port, account, "SELECT 1 SETTINGS readonly = 0")
                assert "SETTING_CONSTRAINT_VIOLATION" in as_account(sb.port, account, "SELECT 1 SETTINGS max_execution_time = 100000")
        assert sb.execute("SELECT count() FROM app.events").strip() == "50000"


@pytest.mark.sandbox
def test_postgres_script_makes_an_account_that_can_pull_and_cannot_write(tmp_path):
    runtime = runtime_or_skip()
    name = f"codecop-pggrant-{uuid.uuid4().hex[:8]}"
    started = subprocess.run([runtime, "run", "-d", "--name", name, *sandbox_run_args(runtime, name, "/var/lib/postgresql/data", "docker.io/library/postgres:17"), "-p", "127.0.0.1::5432",
                              "-e", f"POSTGRES_PASSWORD={PASSWORD}", "docker.io/library/postgres:17",
                              "-c", "shared_preload_libraries=pg_stat_statements"], capture_output=True, text=True)
    if started.returncode != 0:
        pytest.skip(f"could not start postgres: {started.stderr[:200]}")
    try:
        port = int(subprocess.run([runtime, "port", name, "5432/tcp"], capture_output=True, text=True).stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        def psql(sql: str, db: str = "postgres", user: str = "postgres") -> str:
            done = subprocess.run([runtime, "exec", "-i", "-e", f"PGPASSWORD={PASSWORD}", name, "psql", "-X", "-h", "127.0.0.1", "-U", user, "-d", db,
                                   "-v", "ON_ERROR_STOP=1", "-At"], input=sql, capture_output=True, text=True)
            return (done.stdout.strip() + (" ERROR " + done.stderr.strip() if done.returncode else "")).strip()

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and psql("SELECT 1") != "1":
            time.sleep(0.5)
        time.sleep(1.5)       # the image restarts once after initialising
        while time.monotonic() < deadline and psql("SELECT 1") != "1":
            time.sleep(0.5)
        psql("CREATE DATABASE appdb")
        setup = psql("CREATE EXTENSION pg_stat_statements; CREATE SCHEMA app;"
                     "CREATE TABLE app.orders (id bigserial PRIMARY KEY, tenant text NOT NULL, total numeric(10,2), note text);"
                     "CREATE INDEX orders_tenant ON app.orders (tenant);"
                     "CREATE TABLE public.pub (id int, v text); INSERT INTO public.pub SELECT g, 'x' FROM generate_series(1, 100) g;"
                     "INSERT INTO app.orders (tenant, total, note) SELECT 'tenant-' || (g % 40), g, 'private note ' || g FROM generate_series(1, 20000) g; ANALYZE;"
                     f"CREATE ROLE appuser LOGIN PASSWORD '{PASSWORD}'; GRANT ALL ON SCHEMA app TO appuser; GRANT ALL ON ALL TABLES IN SCHEMA app TO appuser;", db="appdb")
        assert "ERROR" not in setup, setup
        psql("SELECT pg_stat_statements_reset();", db="appdb")
        for i in range(15):
            psql(f"SELECT id, total FROM app.orders WHERE tenant = 'tenant-{i}' ORDER BY id DESC LIMIT 20", db="appdb", user="appuser")

        def run(command: str, account: str, *extra: str):
            env = tmp_path / f"{account}.env"
            env.write_text(f"PG_HOST=127.0.0.1\nPG_PORT={port}\nPG_USER={account}\nPG_PASSWORD={PASSWORD}\nPG_DB=appdb\n")
            out = tmp_path / f"out-{account}"
            done = CliRunner().invoke(cli.app, ["db", command, str(tmp_path), "--env-file", str(env), "--out", str(out), *extra], env={"COLUMNS": "250"})
            assert done.exit_code == 0, done.output
            return done.output, out

        checked, _ = run("check", "appuser")
        hints = [line for line in checked.splitlines() if "grant-script" in line]
        assert len(hints) == 1 and "codecop db grant-script --engine postgres" in hints[0], "the application's account can write"

        for account, sample in (("codecop_reader", False), ("codecop_sampler", True)):
            # the script as printed, through psql: it carries its own \connect
            applied = psql(grantscript.postgres_script(account, ["appdb"], ["app"], sample=sample).replace(grantscript.PLACEHOLDER, PASSWORD))
            assert "ERROR" not in applied, applied
            checked, _ = run("check", account)
            assert "grant-script" not in checked
            pulled, out = run("pull", account, "--top", "50", *(["--sample", "--sample-table", "orders"] if sample else []))
            catalog = json.loads((out / "db_catalog.json").read_text())["connections"]["postgres"]
            cap = catalog["capabilities"]
            assert cap["read_only_enforced"] and cap["catalog"] and cap["workload"] and cap["account_can_write"] is False and cap["read_all_stats"], cap
            orders = next(t for t in catalog["tables"] if t["name"] == "orders")
            columns = {c["name"]: c for c in orders["columns"]}
            assert {i["name"] for i in orders["indexes"]} == {"orders_pkey", "orders_tenant"} and "PRIMARY KEY (id)" in orders["create_sql"]
            assert columns["tenant"]["n_distinct"] == 40.0, "planner statistics are visible: that is what SELECT on the tables is granted for"
            work = json.loads((out / "db_workload.json").read_text())["connections"]["postgres"]
            seen = [q for q in work["queries"] if "app.orders" in q["text"] and "ORDER BY id DESC" in q["text"]]
            assert seen and seen[0]["executions"] == 15, "tier B: another role's statements are visible through pg_read_all_stats"
            audit = [json.loads(line) for line in (out / "db_audit.jsonl").read_text().splitlines()]
            assert all(a["ok"] for a in audit), [a for a in audit if not a["ok"]]
            if sample:
                sampled = json.loads((out / "db_sample.json").read_text())["connections"]["postgres"]["tables"][0]
                assert sampled["table"] == "orders" and sampled["ok"] and sampled["sampled_rows"] > 1000

            # with the session's read-only default switched off, the privileges alone must refuse every write
            off = "SET default_transaction_read_only = off; "
            for sql in ("INSERT INTO app.orders (tenant) VALUES ('x')", "UPDATE app.orders SET note = 'x'", "DELETE FROM app.orders", "TRUNCATE app.orders",
                        "DROP TABLE app.orders", "CREATE TABLE app.z (a int)", "CREATE TABLE public.z (a int)", "CREATE SCHEMA s2",
                        "SELECT nextval('app.orders_id_seq')", "SELECT count(*) FROM public.pub", "SELECT pg_read_file('/etc/passwd')",
                        "COPY app.orders TO '/tmp/x'", "CREATE ROLE x"):
                answer = psql(off + sql, db="appdb", user=account)
                assert re.search(r"permission denied|must be owner", answer) and "read-only transaction" not in answer, (account, sql, answer)
            rows = psql(off + "SELECT count(*) FROM app.orders", db="appdb", user=account)
            assert rows.endswith("20000") if sample else "permission denied for schema app" in rows, "rows are readable only with --sample"
        assert psql("SELECT count(*) FROM app.orders", db="appdb") == "20000"
    finally:
        remove_sandbox(runtime, name)       # the container and its volumes
