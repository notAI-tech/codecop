"""Two CLI processes must agree on what the generated sandbox kept."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from codecop.engines.base import SandboxError, find_runtime


@pytest.mark.sandbox
@pytest.mark.parametrize("engine,version", [("postgres", "17"), ("clickhouse", "26.6")])
def test_reuse_across_cli_processes(tmp_path, engine, version):
    try:
        find_runtime()
    except SandboxError as exc:
        pytest.skip(str(exc))
    src, out = tmp_path / "src", tmp_path / "out"
    src.mkdir()
    if engine == "postgres":
        ddl = "CREATE TABLE events (id BIGSERIAL PRIMARY KEY, customer_id BIGINT NOT NULL, amount INTEGER NOT NULL);"
        query = 'import psycopg\ndef read(cur):\n    cur.execute("SELECT id FROM events WHERE customer_id = %s", (1,))'
    else:
        ddl = "CREATE TABLE events (id UInt64, customer_id UInt32, amount UInt32) ENGINE = MergeTree ORDER BY customer_id;"
        query = 'import clickhouse_connect\ndef read(client):\n    return client.query("SELECT sum(amount) FROM events WHERE customer_id = 1")'
    (src / "schema.sql").write_text(ddl)
    (src / "view.py").write_text(query)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/"src"),
               CODECOP_STATE_DIR=str(tmp_path/"state"), CODECOP_TESTDATA="local",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "example"]):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=src, env=env, check=True)

    def cli(*args):
        result = subprocess.run([sys.executable, "-m", "codecop.cli", *args, str(src), "--out", str(out)],
                                cwd=src, env=env, capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def scan():
        cli("scan", "--no-agent", "--no-upload", "--yes", "--parts", "database", "--engine", engine,
            "--engine-version", version, "--max-rows", "100000")
        record, = json.loads(cli("data", "list", "--json"))
        assert record["state"] == "sealed"
        return record

    try:
        first = scan()
        assert first["last_run"]["tables_loaded"] == 1
        again = scan()
        assert first["data_clock"] == again["data_clock"]
        assert again["last_run"]["tables_reused"] == 1 and again["last_run"]["tables_loaded"] == 0
        assert any(t["name"] == "events" and t["reused"] for t in again["tables"])
        if engine == "postgres":
            cli("data", "grow", "--table", "events", "--rows", "30000")
            grown = scan()
            assert grown["last_run"]["tables_loaded"] == 1
            assert any(t["rows"] == 30000 for t in grown["tables"])
            cli("data", "refresh")
            rebuilt = scan()
            assert rebuilt["last_run"]["tables_reused"] == 0
            assert rebuilt["targets"]["tables"] == {"events": 30000}
    finally:
        if (out / "testdata" / f"database-{engine}.json").exists():
            cli("data", "rm", "--engine", engine)
    assert not json.loads(cli("data", "list", "--json"))
