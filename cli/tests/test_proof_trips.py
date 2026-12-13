"""What tripped agents using the proof list: an answer by reading refused, real edits flagged as unchanged, a write asked
whether it reads no more, a file name with a space not read, a timing that cannot be measured held against the change."""

from __future__ import annotations

import pytest

from codecop import proofs
from test_proof_precision import SCHEMA, repo, rows  # noqa: F401


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))

def test_a_check_row_read_not_run_is_recorded_as_a_skip(tmp_path):
    from codecop.proofs import run as RUN
    base = {"db/schema.sql": SCHEMA,
            "app/job.py": "def run(cur, users):\n    for uid in users:\n        cur.execute(\"SELECT total FROM orders WHERE user_id = %s\", (uid,))\n"}
    root = repo(tmp_path, base, {"app/job.py": base["app/job.py"].replace("WHERE user_id = %s", "WHERE user_id = %s AND total > 0")})
    loop = rows(proofs.what_to_prove(root), "loop")[0]
    got = proofs.prove(root, loop["id"], answer={"ran": "no", "at": "app/job.py:2-3"}, found="nothing", because="users is one page of 50")
    assert got["item"]["counted"] == "done" and got["item"]["words"] == "Skipped"
    assert got["recorded"][0]["reason"].startswith("Read, not run: app/job.py:2-3") and "Recorded as read, not run" in got["answer"]
    with pytest.raises(RUN.ProveError, match="file:line of the code you read"):
        proofs.prove(root, loop["id"], answer={"ran": "no", "at": "I read it"})
    with pytest.raises(RUN.ProveError, match="has no answer form"):
        proofs.prove(root, loop["id"], answer={"items_at_most": 5})


def test_fixed_on_a_function_first_listed_after_the_agents_edit_is_not_flagged(tmp_path):
    base = {"app/a.py": "def f(x):\n    return x > 0\n\n\ndef g(x):\n    return x\n"}
    root = repo(tmp_path, base, {"app/a.py": "def f(x):\n    return x >= 0\n\n\ndef g(x):\n    return x\n"})
    proofs.what_to_prove(root)          # CodeCop lists the change: g is not part of it
    (root / "app" / "a.py").write_text("def f(x):\n    return x >= 0\n\n\ndef g(x):\n    return x or 0\n")     # the agent's fix
    got = proofs.prove(root, "app/a.py:g", found="fixed", because="g returned None for 0")
    assert "Flagged" not in got["answer"]
    # a function CodeCop listed, said fixed without a change since: flagged as before
    got = proofs.prove(root, "app/a.py:f", found="fixed", because="f was off by one")
    assert "Flagged: Says fixed, but the code did not change" in got["answer"]


def test_a_file_name_with_a_space_is_read(tmp_path):
    from codecop.proofs import change as CH
    root = repo(tmp_path, {"app/my flow.py": "def f():\n    return 1\n"}, {"app/my flow.py": "def f():\n    return 2\n"})
    ch = CH.read(root)
    assert [f["path"] for f in ch["files"]] == ["app/my flow.py"]
    doc = proofs.what_to_prove(root)
    assert doc["change"]["files"][0]["read"] is True
    assert CH._path_of('"b/caf\\303\\251 \\"x\\".py"') == 'b/café "x".py'


def test_a_write_is_asked_what_a_write_must_show_and_a_name_says_what_it_does(tmp_path):
    base = {"db/schema.sql": SCHEMA, "app/w.py": "def f(cur):\n    return 1\n"}
    root = repo(tmp_path, base, {"app/w.py": "def f(cur, uid):\n    cur.execute(\"UPDATE orders SET total = 0 WHERE user_id = %s\", (uid,))\n"
                                             "    cur.execute(\"INSERT INTO orders (user_id, total) VALUES (%s, 0)\", (uid,))\n"})
    got = {it["detail"]["statement"]: it for it in rows(proofs.what_to_prove(root), "query")}
    assert got["update"]["must_show"] == ["touches only the rows it should"] and got["insert"]["must_show"] == ["writes once, not per item"]
    from codecop.proofs import items as IT
    assert IT._sql_name({"symbol": "searchSmart", "statement": "select", "tables": []}) == "searchSmart: a read (its tables not named)"


def test_a_read_codecop_cannot_read_whole_says_so_in_plain_words():
    # a real comment showed the parser's own text ("Expected table name but got <Token token_type: ...")
    from codecop.proofs import items as IT
    words = IT.unreadable("SELECT a FROM t WHERE «groups» AND", "postgres")
    assert words == "it could not follow `groups`" and "Token" not in words
    assert IT.unreadable("SELECT a FROM t WHERE b = $1", "postgres") == ""
    assert IT.unreadable("SELECT a FROM WHERE AND", "postgres") == "the text it put together is not one SQL statement it can read"
    assert IT.unreadable("", "postgres").startswith("it is put together at run time")


def test_an_empty_list_reads_as_a_normal_result(tmp_path):
    root = repo(tmp_path, {"app/a.py": "def f(x):\n    return x\n"}, {"app/a.py": "def f(x):\n    return x + 1\n"})
    doc = proofs.what_to_prove(root)
    assert doc["said"].startswith("Nothing to check in this change, which is fine") and "Looked at: 1 of 1 changed file read" in doc["said"]


def test_read_not_run_is_one_shape_on_every_surface():
    from codecop.proofs import rules
    assert rules.read_not_run({"ran": "no", "at": "a.py:3"}) == "Read, not run: a.py:3"
    assert rules.read_not_run({"ran": False, "at": "a.py:3-9", "how": "a page of 50"}) == "Read, not run: a.py:3-9 (a page of 50)"
    assert rules.read_not_run({"ran": "yes", "at": "a.py:3"}) == "" and rules.read_not_run({"rows_tested": {}}) == ""
    with pytest.raises(ValueError, match="file:line"):
        rules.read_not_run({"ran": "no", "at": "the loop"})
