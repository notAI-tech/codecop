"""`codecop db check --json PATH`: the capability check as a file, for the hosted check job. Additive: same table, same
exit code. The file names a connection by its label only: never a host, user, password, database or connection string.
No real database is contacted (a closed port on 127.0.0.1, and capability rows made here)."""

from __future__ import annotations

import json
import socket

from typer.testing import CliRunner

from codecop import cli, dbcli
from codecop.realdb import Connection, Secret

HOST, USER, PASSWORD, DATABASE = "db-private-host.internal.example", "secret_account", "pw-Very-Secret-1", "secret_database"


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _leaks(text: str) -> list[str]:
    return [v for v in (HOST, USER, PASSWORD, DATABASE, "postgres://", "clickhouse://") if v in text]


def test_document_holds_label_ok_kind_and_capabilities_only():
    conn = Connection("analytics", "clickhouse", HOST, 8443, USER, Secret(PASSWORD), DATABASE, True, "x.env")
    cap = {"engine": "clickhouse", "version": "24.8.1", "read_only_enforced": True, "account_can_write": False}
    failed = Connection("orders", "postgres", HOST, 5432, USER, Secret(PASSWORD), DATABASE, True, "x.env")
    doc = dbcli.check_document([(conn, cap, ""), (failed, None, f"Authentication failed for {USER}@{HOST}/{DATABASE} ({PASSWORD})")])
    assert set(doc["connections"]) == {"analytics", "orders"}
    assert doc["connections"]["analytics"] == {"ok": True, "error_kind": "", "capabilities": cap}
    assert doc["connections"]["orders"] == {"ok": False, "error_kind": "auth", "capabilities": None}
    assert _leaks(json.dumps(doc)) == []


def test_error_kinds_are_fixed_words():
    assert dbcli.error_kind("certificate verify failed") == "tls"
    assert dbcli.error_kind("Connection refused") == "unreachable"
    assert dbcli.error_kind("timed out") == "timeout"
    assert dbcli.error_kind("something else") == "other"


def test_command_writes_the_file_and_keeps_its_exit_code(tmp_path):
    port = _closed_port()
    env = tmp_path / "db.env"
    env.write_text(f'PG_HOST=127.0.0.1\nPG_PORT={port}\nPG_USER={USER}\nPG_PASSWORD="{PASSWORD}"\nPG_DATABASE={DATABASE}\nPG_SECURE=false\n')
    out = tmp_path / "check.json"
    result = CliRunner().invoke(cli.app, ["db", "check", str(tmp_path), "--env-file", str(env), "--out", str(tmp_path / "o"),
                                          "--json", str(out)])
    assert result.exit_code == 1          # nothing connected: the same exit code as without --json
    doc = json.loads(out.read_text())
    entry = doc["connections"]["postgres"]
    assert entry["ok"] is False and entry["capabilities"] is None and entry["error_kind"] in ("unreachable", "other", "timeout")
    assert _leaks(out.read_text()) == []
