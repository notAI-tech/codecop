"""The proof list asks about code the change wrote: rows for statements, loops and screens the change did not write are
counted, not listed (moved or re-indented statements, a rename around a loop, reads of one row by its id, calls that
replace a call the base made), and near-identical screen rows are one row."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codecop import proofs
from codecop.proofs import items as IT


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))


def repo(tmp: Path, base: dict, change: dict) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)

    def write(files):
        for p, t in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(t)

    def git(*a):
        subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    write(base)
    git("add", "-A")
    git("-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "base")
    write(change)
    return tmp


def rows(doc: dict, kind: str) -> list[dict]:
    return [it for it in doc["items"] if it["kind"] == kind]


SCHEMA = "CREATE TABLE orders (id bigint PRIMARY KEY, user_id bigint, total int, note text);\n"


def test_a_read_of_one_row_by_its_id_is_not_a_row():
    assert IT.by_key("SELECT id, total FROM orders WHERE id = %s")
    assert IT.by_key('select "o"."id" from "orders" "o" where "o"."id" = $1 and "o"."deleted" = false limit 1')
    assert IT.by_key("SELECT * FROM orders WHERE user_id = ? AND id = ? LIMIT 1")
    assert not IT.by_key("SELECT * FROM orders WHERE user_id = %s")
    assert not IT.by_key("SELECT * FROM orders WHERE id IN (%s)")
    assert not IT.by_key("SELECT * FROM orders WHERE id = %s OR user_id = %s")
    assert not IT.by_key("SELECT * FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = %s")
    assert not IT.by_key("UPDATE orders SET total = 1 WHERE id = %s")


def test_statements_the_change_did_not_write_are_counted(tmp_path):
    base = {"db/schema.sql": SCHEMA,
            "app/q.py": "def totals(cur, uid):\n    cur.execute(\"SELECT total FROM orders WHERE user_id = %s ORDER BY total\", (uid,))\n    return cur.fetchall()\n"}
    root = repo(tmp_path, base, {
        # the same statement, re-indented under a new `if` (only its line was touched), a new read by id, and a new read
        "app/q.py": "def totals(cur, uid):\n    if uid:\n        cur.execute(\"SELECT total FROM orders WHERE user_id = %s ORDER BY total\", (uid,))\n"
                    "    return cur.fetchall()\n\n\ndef one(cur, oid):\n    cur.execute(\"SELECT id, total FROM orders WHERE id = %s\", (oid,))\n"
                    "    return cur.fetchone()\n\n\ndef notes(cur, uid):\n    cur.execute(\"SELECT note FROM orders WHERE user_id = %s AND note IS NOT NULL\", (uid,))\n"
                    "    return cur.fetchall()\n"})
    doc = proofs.what_to_prove(root)
    assert [it["symbol"] for it in rows(doc, "query")] == ["notes"]
    notes = " ".join(doc["coverage"]["notes"])
    assert "1 statement on changed lines not listed" in notes and "1 read of one row by its id, or of no table" in notes


def test_a_loop_is_listed_for_a_new_loop_or_a_changed_statement_in_it_not_for_another_body_line(tmp_path):
    base = {"db/schema.sql": SCHEMA,
            "app/job.py": "import logging\n\n\ndef run(cur, users):\n    for uid in users:\n        logging.info('user %s', uid)\n"
                          "        cur.execute(\"SELECT total FROM orders WHERE user_id = %s\", (uid,))\n"}
    renamed = base["app/job.py"].replace("logging.info('user %s', uid)", "logging.debug('user %s', uid)")
    root = repo(tmp_path / "a", base, {"app/job.py": renamed})
    doc = proofs.what_to_prove(root)
    assert not rows(doc, "loop") and any("another line of its body changed" in n for n in doc["coverage"]["notes"])
    edited = base["app/job.py"].replace("WHERE user_id = %s", "WHERE user_id = %s AND total > 0")
    doc = proofs.what_to_prove(repo(tmp_path / "b", base, {"app/job.py": edited}))
    assert [it["change"] for it in rows(doc, "loop")] == ["statement in a loop changed"]


def test_screen_rows_alike_in_other_files_are_one_row(tmp_path):
    page = "export default function Page() {\n  return <div><h1>Hi</h1></div>;\n}\n"
    new = "export default function Page() {\n  return <div><h1>Hi</h1><button onClick={() => share()}>Share</button></div>;\n}\n"
    base = {f"web/app/{r}/page.tsx": page for r in ("albums", "photos", "tags")}
    root = repo(tmp_path, base, {f"web/app/{r}/page.tsx": new for r in ("albums", "photos", "tags")})
    doc = proofs.what_to_prove(root)
    got = rows(doc, "screen")
    assert len(got) == 1 and len(got[0]["detail"]["alike"]) == 2 and "and 2 more like it" in got[0]["what"]
    assert any("2 screen rows folded into a near-identical one" in n for n in doc["coverage"]["notes"])


def test_a_call_that_replaces_one_the_base_made_is_not_a_new_path():
    from codecop.proofs import reach
    base = "def h(ctx, err):\n    ctx.server_error('load', err)\n    return 1\n"
    head = ["def h(ctx, err):", "    ctx.api_error_internal(err)", "    return 1"]
    f = {"path": "a.py", "lines": [[2, 2]]}
    assert reach._replaced(f, 2, head, base, "api_error_internal", {})
    head2 = ["def h(ctx, err):", "    ctx.server_error('load', err)", "    audit(ctx, err)", "    return 1"]
    assert not reach._replaced(f, 3, head2, base, "audit", {})


def test_generated_files_and_reads_of_no_table_are_not_rows(tmp_path):
    gen = "-- NOTE: This file is auto generated by ./sql-generator\n\n-- Repo.find\nselect * from orders where user_id = $1\n"
    base = {"db/schema.sql": SCHEMA, "app/queries/orders.sql": gen, "app/lock.py": "def lock(cur):\n    return 1\n"}
    root = repo(tmp_path, base, {
        "app/queries/orders.sql": gen.replace("user_id = $1", "user_id = $1 and total > 0"),
        "app/lock.py": "def lock(cur, key):\n    cur.execute(\"SELECT pg_advisory_xact_lock(hashtext(%s))\", (key,))\n"})
    doc = proofs.what_to_prove(root)
    files = {f["path"]: f for f in doc["change"]["files"]}
    assert files["app/queries/orders.sql"]["read"] is False and not rows(doc, "query")


def test_a_screen_that_only_passes_props_to_a_listed_component_is_named_on_its_row():
    def screen(sym, tags, where):
        return {"kind": "screen", "symbol": sym, "where": where, "detail": {"elements": [{"tag": t} for t in tags]}}
    items = [screen("Picker", ["select", "Button"], "web/Picker.tsx:4"), screen("SettingsRow", ["Picker"], "web/Row.tsx:9"),
             screen("Modal", ["Picker", "Button"], "web/Modal.tsx:3")]
    notes: list = []
    IT._fold_hosts(items, notes)
    assert [it["symbol"] for it in items] == ["Picker", "Modal"] and items[0]["detail"]["rendered_by"] == ["web/Row.tsx:9"]
