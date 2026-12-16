"""Discovery uses a command's actual path, interpreter and published entry point."""
from pathlib import Path

import pytest

from codecop.discover import discover
from codecop.discover.commands import published

SOURCE = """
import sqlite3
def main():
    db = sqlite3.connect("data.db")
    db.execute("CREATE TABLE IF NOT EXISTS notes (text TEXT)")
    db.execute("SELECT text FROM notes")
if __name__ == "__main__":
    main()
"""


@pytest.mark.parametrize("interpreter", ["/usr/bin/python3", "/usr/bin/env python", "/usr/bin/env -S python3.12 -u"])
def test_extensionless_sql_command(tmp_path, interpreter):
    path = tmp_path / "lookup"
    path.write_text("#!" + interpreter + SOURCE)
    inv = discover(tmp_path)
    query, = [s for s in inv["call_sites"] if s["statement"] == "select"]
    assert query["file"] == "lookup" and query["engine"] == "sqlite"
    assert query["role"] == "script"
    assert any(t["name"] == "notes" for t in inv["tables"])
    (tmp_path / "debian").mkdir()
    (tmp_path / "debian/app.install").write_text("./lookup usr/bin/\n")
    inv = discover(tmp_path)
    query, = [s for s in inv["call_sites"] if s["statement"] == "select"]
    assert query["role"] == "app" and query["published_commands"] == ["lookup"]
    assert not discover(tmp_path, exclude=["lookup"])["call_sites"]
    path.write_text("#!/bin/sh" + SOURCE)
    assert not discover(tmp_path)["call_sites"]


def test_skip_other_interpreters_hidden_files_symlinks_and_oversize(tmp_path):
    for filename, command in [("perl", "/usr/bin/perl"), ("shell", "/bin/sh python3"),
                              ("other", "/usr/bin/env pythonista"), (".hidden", "/usr/bin/python")]:
        (tmp_path / filename).write_text("#!" + command + SOURCE)
    (tmp_path / "linked").symlink_to(tmp_path / ".hidden")
    (tmp_path / "large").write_text("#!/usr/bin/env python3" + SOURCE + "#" * 200)
    inv = discover(tmp_path, max_file_bytes=256)
    assert not inv["call_sites"]
    assert [f["file"] for f in inv["skipped_files"]] == ["large"]


def test_installed_paths_must_be_explicit_commands(tmp_path):
    (tmp_path / "debian").mkdir()
    (tmp_path / "debian/install").write_text(
        "bin/a bin/b /usr/bin/ # commands\n# docs usr/bin\nsvc etc/init.d\nsrc/* usr/bin\n"
    )
    assert published(tmp_path, {"bin/a", "bin/b", "docs", "svc", "src/a"}) == {"bin/a", "bin/b"}


def test_extensionless_command_imports_orm_models(tmp_path: Path):
    (tmp_path / "models.py").write_text("""
from peewee import Model, CharField, SqliteDatabase
class Note(Model):
    text = CharField()
    class Meta:
        database = SqliteDatabase("notes.db")
""")
    (tmp_path / "lookup").write_text("""#!/usr/bin/python3
from models import Note
def notes():
    return list(Note.select().where(Note.text == 'abc'))
""")
    sites = discover(tmp_path)["call_sites"]
    assert any(s["file"] == "lookup" and s["resolution"] == "orm" and "note" in s["sql"] for s in sites)
