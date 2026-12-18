"""Expected values ("Expected") and a new query's limit ("Holds up to"): the shared rules (proofs/rules.py), what grows by
reading (proofs/limits.py), what a change adds with no expected value (proofs/expect.py), `note` and `context` with no
scan, and the row a query's sizes make. Names are invented."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codecop import mcpserver, proofs, statedir
from codecop.proofs import ci, expect as EX, limits as LM, rules

SCHEMA = ("CREATE TABLE album (id uuid PRIMARY KEY, owner_id uuid NOT NULL, title text);\n"
          "CREATE TABLE photo (id uuid PRIMARY KEY, owner_id uuid NOT NULL, path text, taken_at timestamptz);\n"
          "CREATE TABLE album_photo (album_id uuid NOT NULL, photo_id uuid NOT NULL, PRIMARY KEY (album_id, photo_id));\n"
          "CREATE TABLE member (id uuid PRIMARY KEY, email text UNIQUE, team_id uuid);\n")
LIST = ("def album_photos(db, album_id):\n"
        "    return db.fetch('SELECT p.id, p.path FROM album_photo ap JOIN photo p ON p.id = ap.photo_id WHERE ap.album_id = $1 "
        "ORDER BY p.taken_at', album_id)\n")
BY_EMAIL = "def member(db, email):\n    return db.fetchrow('SELECT id, team_id FROM member WHERE email = $1', email)\n"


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


def call(srv, name: str, args: dict) -> dict:
    return srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]


def text(res: dict) -> str:
    return res["content"][0]["text"]


def sizes(*pts, table="album_photo", plan="Nested Loop / Index Scan on album_photo_pkey"):
    return {"grows": "as named", "statement": "prepared", "command": "psql -c 'EXECUTE q(...)'",
            "sizes": [{"size": n, "rows": {table: n, "photo": 1_000_000}, "data": "generated", "runs": 7, "p50_ms": ms, "p95_ms": ms * 1.2,
                       "rows_returned": n, "result_bytes": n * 80, "temp_bytes": 0, "plan": plan} for n, ms in pts]}


# ---- expected values: the lines ----------------------------------------------------------------------------------------

def test_an_expected_line_reads_what_and_an_exact_number_with_its_unit():
    got = rules.expected_line("photos per album: up to 100,000 (user)")
    assert (got["what"], got["dim"], got["n"], got["source"], got.get("upto")) == ("photos per album", "how_much", 100_000, "user", True)
    assert rules.line_words(got).startswith("photos per album: up to 100,000 (user, ")
    assert rules.expected_line("export API: 5 calls at once")["dim"] == "how_often"
    t = rules.expected_line("export API: 2 s (code: api/export.py:40)")
    assert (t["dim"], t["n"], t["kind"], rules.source_words(t)) == ("fits_in", 2000, "time", "code: api/export.py:40")
    assert rules.expected_line("faces: 4M")["n"] == 4_000_000 and rules.expected_line("upload: 20 MB")["dim"] == "how_much"
    assert rules.expected_line("reply: 50 MB budget")["dim"] == "fits_in"
    assert rules.is_guess(rules.expected_line("rows: 10")) and not rules.is_guess(rules.expected_line("rows: 10", source="user"))
    for bad, words in (("hundreds of rows", "is `<what>: <number with unit>`"), ("rows: hundreds", "give a number"),
                       ("x: 5 (code)", "names its line"), (": 5", "name what the number is about")):
        with pytest.raises(ValueError, match=words):
            rules.expected_line(bad)


def test_a_guess_never_replaces_a_confirmed_number_and_a_person_confirms_guesses():
    user = rules.clean_expected({"expected": {"item": "album_photo", "kind": "table", "where": "db/schema.sql",
                                              "lines": [rules.expected_line("photos per album: 100,000", source="user")]}})
    guess = rules.clean_expected({"expected": {"item": "album_photo", "kind": "table", "where": "",
                                               "lines": [rules.expected_line("photos per album: 500"), rules.expected_line("albums per owner: 40")]}})
    merged, kept = rules.merge_expected(user, guess)
    lines = {ln["what"]: ln for ln in merged["expected"]["lines"]}
    assert lines["photos per album"]["n"] == 100_000 and lines["albums per owner"]["n"] == 40 and kept
    done = rules.confirm_lines(merged, "ana")
    assert not any(rules.is_guess(ln) for ln in done["expected"]["lines"])
    assert "albums per owner: 40 (confirmed by ana" in rules.expected_text(done)
    assert rules.clean_expected({"expected": {"item": "x", "lines": [{"what": "rows", "n": "lots"}]}}) is None


def test_limit_vs_load_is_arithmetic_only_when_both_numbers_are_known():
    assert rules.load_line({"items": 50, "each_ms": 250, "at_once": 16, "what": "extras"}, {"time_ms": 1000, "where": "svc.py:40"}) == \
        "50 extras × 250 ms each, 16 at once ≈ 1 s, against a 1 s time limit (svc.py:40): no room left"
    assert "the code caps it at 500" in rules.load_line({"items": 100_000, "what": "photos"}, {"cap": 500})
    assert rules.load_line({"items": 50}, {}) == "" and rules.load_line({}, {"time_ms": 1000}) == ""


# ---- the fit ---------------------------------------------------------------------------------------------------------------

def test_the_fit_interpolates_a_crossing_and_extrapolates_at_least_linearly():
    pts = lambda *xy, plan="Seq Scan": [{"size": n, "p50_ms": ms, "plan": plan} for n, ms in xy]     # noqa: E731
    crossed = rules.fit(pts((3, 100), (30, 1100), (300, 10600)), 1000)
    assert crossed["how"] == "crossed" and 25 < crossed["limit"] < 30
    up = rules.fit(pts((1000, 0.5), (10_000, 2), (100_000, 8)), 1000)       # k 0.6 between the last two: taken as linear
    assert up["how"] == "extrapolated" and up["k"] == 1.0 and up["limit"] == pytest.approx(12_500_000)
    assert rules.fit(pts((1000, 0.4), (10_000, 0.42), (100_000, 0.45)), 1000)["how"] == "flat"
    plans = [{"size": 1, "p50_ms": 1, "plan": "Nested Loop"}, {"size": 10, "p50_ms": 9, "plan": "Nested Loop"},
             {"size": 100, "p50_ms": 50, "plan": "Hash Join"}]
    assert rules.fit(plans, 1000)["how"] == "unsure" and rules.fit(plans, 1000)["limit"] is None


def test_codecop_computes_the_limit_and_says_problem_found_below_the_expected_value():
    spec = {"name": "lookup", "unit": "names per call", "budget_ms": 1000, "expected": {"n": 300, "words": "names per call: 300 (user)"}}
    fig = rules.figures_of({"grows": "as named", "statement": "prepared", "command": "x", "sizes": [
        {"size": n, "rows": {"t": 1}, "data": "generated", "runs": 5, "p50_ms": ms, "p95_ms": ms, "rows_returned": n, "plan": "Nested Loop"}
        for n, ms in ((3, 100), (30, 1100), (300, 10600))]}, spec)
    lim = rules.limit_of(fig, spec)
    assert lim["verdict"] == "problem" and rules.limit_outcome(lim) == "does_not_hold"
    assert rules.limit_words(fig, lim, spec) == ("`lookup`: holds up to about 27 names per call (3 / 30 / 300 → 0.10 / 1.1 / 10.6 s; "
                                                 "p50 passes the 1 s budget there). Expected: names per call: 300 (user). Problem found.")
    one = rules.figures_of({"grows": "as named", "statement": "prepared", "command": "x", "sizes": [
        {"size": 300, "rows": {"t": 1}, "data": "generated", "runs": 5, "p50_ms": 0.4, "p95_ms": 0.5, "rows_returned": 3, "plan": "Index Scan"}]},
        {**spec, "budget_ms": 100})
    assert rules.limit_of(one, {**spec, "budget_ms": 100})["verdict"] == "holds"
    with pytest.raises(ValueError, match="only at an expected value someone confirmed"):
        rules.figures_of(dict(one, sizes=one["sizes"]), {**spec, "expected": {**spec["expected"], "guess": True}})


# ---- what grows, by reading ------------------------------------------------------------------------------------------------

def test_what_grows_is_named_by_how_each_table_is_reached():
    idx = {"album_photo": [{"cols": ["album_id", "photo_id"], "unique": True}], "photo": [{"cols": ["id"], "unique": True},
           {"cols": ["owner_id", "taken_at"], "unique": False}], "member": [{"cols": ["id"], "unique": True}, {"cols": ["email"], "unique": True}]}
    per = LM.driver_of("SELECT p.id FROM album_photo ap JOIN photo p ON p.id = ap.photo_id WHERE ap.album_id = $1", idx)
    assert (per["kind"], per["grows"], per["table"]) == ("per", "album_photo rows per album_id", "album_photo")
    assert LM.driver_of("SELECT id FROM member WHERE email = $1", idx)["nothing"]
    assert LM.driver_of("SELECT * FROM photo WHERE owner_id = $1 ORDER BY taken_at DESC LIMIT 50", idx)["nothing"]
    assert LM.driver_of("SELECT id FROM photo WHERE lower(path) = ANY($1)", idx)["kind"] == "list"
    assert LM.driver_of("SELECT id FROM photo WHERE id IN ($1, $2)", idx)["nothing"]        # a written list is fixed
    whole = LM.driver_of("SELECT owner_id, count(*) FROM photo WHERE taken_at > $1 GROUP BY owner_id", idx)
    assert whole["grows"] == "rows in photo" and "unique values of owner_id" in whole["why"]
    assert LM.driver_of("SELECT json_agg(p.*) FROM photo p WHERE p.owner_id = $1", idx)["bytes"]
    assert "give it as the app sends it" in LM.driver_of("", idx)["unread"]


def test_indexes_are_read_from_sql_prisma_and_models(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "s.sql").write_text(SCHEMA + "CREATE INDEX photo_owner ON photo (owner_id, taken_at);\n")
    (tmp_path / "schema.prisma").write_text('model Tag {\n  id String @id\n  name String\n  @@index([name])\n  @@map("tag")\n}\n')
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    idx = LM.schema_indexes(tmp_path, [])
    assert {"cols": ["album_id", "photo_id"], "unique": True} in idx["album_photo"] and {"cols": ["email"], "unique": True} in idx["member"]
    assert {"cols": ["owner_id", "taken_at"], "unique": False} in idx["photo"] and {"cols": ["name"], "unique": False} in idx["tag"]


# ---- the change: the missing expected values, the row's ask, the answer ---------------------------------------------------

def _change(tmp_path) -> Path:
    return repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": BY_EMAIL},
                {"app/repo.py": BY_EMAIL + "\n\n" + LIST,
                 "migrations/0002_share.sql": "CREATE TABLE share (id uuid PRIMARY KEY, album_id uuid NOT NULL);\n",
                 "app/routes.py": "router = None\n\n@router.get('/albums/{album_id}/photos')\nasync def photos(album_id: str, limit: int = 500):\n    return []\n"})


def test_the_change_names_at_most_three_missing_expected_values_and_the_row_asks_three_sizes(tmp_path):
    root = _change(tmp_path)
    doc = proofs.what_to_prove(root)
    (q,) = [it for it in doc["items"] if it["kind"] == "query"]
    spec = q["detail"]["limit"]
    assert spec["grows"] == "album_photo rows per album_id" and spec["sizes"] == [10_000, 100_000, 1_000_000] and spec["budget_ms"] == 1000
    assert "No expected value: ask your user how many album_photo rows per album_id at most?" in rules.spec_words(spec)
    miss = doc["expected"]["missing"]
    assert [m["kind"] for m in miss] == ["table", "api", "query"] and len(miss) <= rules.EXPECTED_MISSING_MAX
    assert "limit = 500 (app/routes.py:4)" in miss[1]["line"]
    assert any("note {kind: \"expect\"" in doc["expected"]["how"] for _ in [0])


def test_note_with_no_scan_records_expected_values_outside_the_checkout_and_the_row_is_sized_by_them(tmp_path):
    root = _change(tmp_path)
    srv = mcpserver.Server(None, None, root=root, extended=True)
    res = call(srv, "note", {"kind": "expect", "item": "album_photo", "item_kind": "table", "path": "app/repo.py#album_photos",
                             "expected": ["album_photo rows per album: up to 100,000", "photos API: 5 calls at once"], "source": "user"})
    assert not res["isError"], text(res)
    assert "album_photo rows per album: up to 100,000 (user" in text(res)
    assert not (root / ".codecop-learnings").exists()          # CodeCop's store, never the code
    assert (statedir.base() / "codecop.db").is_file()
    again = call(srv, "note", {"kind": "expect", "item": "album_photo", "path": "app/repo.py#album_photos",
                               "expected": ["album_photo rows per album: 50"]})
    assert "Kept as confirmed" in text(again)
    ctx = text(call(srv, "context", {"files": ["app/repo.py"]}))
    assert "album_photo rows per album: up to 100,000 (user" in ctx
    doc = proofs.what_to_prove(root)
    (q,) = [it for it in doc["items"] if it["kind"] == "query"]
    spec = q["detail"]["limit"]
    assert spec["sizes"] == [1000, 10_000, 100_000] and spec["expected"]["n"] == 100_000 and not spec["expected"]["guess"]
    assert "query" not in [m["kind"] for m in doc["expected"]["missing"]]
    slow = sizes((1000, 12), (10_000, 130), (100_000, 1300))
    got = proofs.prove(root, q["id"], answer=slow)
    assert got["item"]["words"] == "Problem found" and "holds up to about 77,000 album_photo rows per album_id" in got["answer"]
    assert "Expected: album_photo rows per album: up to 100,000 (user" in got["answer"] and "Problem found." in got["answer"]
    fixed = sizes((1000, 0.5), (10_000, 0.55), (100_000, 0.6))
    after = proofs.prove(root, q["id"], answer=fixed, found="fixed", because="paged by taken_at")
    fig = next(p for p in after["item"]["proof"] if p["state"] == rules.FIGURES_STATE)
    assert fig["status"] == "claimed" and "the result passes 50 MB there" in after["answer"] and "Holds to 6.2× the expected size." in after["answer"]
    summary = ci.limits_of(proofs.what_to_prove(root)["items"], None)
    assert summary["limits"][0]["verdict"] == "holds"
    lines = ci.section({"items": [1], "strip": {}, "limits": summary["limits"], "expected": {"recorded": ["x"], "missing": []}})
    assert "Queries: 1 limit recorded · [view](codecop:change)" in lines and "Expected values: 1 recorded · [view](codecop:expected)" in lines
    assert not any("holds up to" in x for x in lines), "the limit's own words are on the change page, not in the comment"


def test_a_read_where_nothing_grows_is_not_asked_for_sizes(tmp_path):
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/a.py": "X = 1\n"},
                {"app/a.py": "def team(db, email):\n    return db.fetch('SELECT id, team_id FROM member WHERE email = $1 AND team_id IS NOT NULL', email)\n"})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    assert q["detail"]["limit"]["nothing"] and q["not_checked"][rules.FIGURES_STATE].startswith("nothing grows")
    assert not rules.required_state(q, rules.FIGURES_STATE)
    from codecop.proofs import run as RUN
    with pytest.raises(RUN.ProveError, match="nothing grows in this read"):
        proofs.prove(root, q["id"], answer=sizes((10, 1), (100, 1), (1000, 1), table="member"))


def test_the_server_keeps_the_limit_detail_as_words_and_numbers():
    spec = {"name": "q", "grows": "rows in t", "sizes": [1, 10, 100], "budget_ms": 100.0, "sql": "SELECT secret", "expected": {"n": 5, "id": "L-0123abcd"}}
    got = rules.clean_spec(spec)
    assert "sql" not in got and got["expected"] == {"n": 5.0, "words": "", "guess": False, "id": "L-0123abcd"}
    assert rules.clean_limit({"limit": 3.5, "verdict": "problem", "how": "crossed", "x": float("nan"), "expected_id": "L-0123abcd"}) == \
        {"limit": 3.5, "how": "crossed", "verdict": "problem", "expected_id": "L-0123abcd"}


def test_load_lines_pair_a_recorded_load_with_a_limit_in_the_code(tmp_path):
    root = repo(tmp_path, {"app/extras.py": "X = 1\n"}, {"app/extras.py": "TIMEOUT_MS = 1000\nCONCURRENCY = 16\n\ndef review(items):\n    for x in items:\n        call(x)\n"})
    entries = [{"id": "L-00000001", "status": "active", "kind": "expect", "about": ["file:app/extras.py"], "basis": "claimed",
                "value": rules.clean_expected({"expected": {"item": "extras review", "where": "app/extras.py", "lines": [
                    rules.expected_line("extras per request: 50"), rules.expected_line("review call: 250 ms each")]}})}]
    items = [{"id": "l_1", "kind": "loop", "file": "app/extras.py", "line": 5}]
    EX.load_lines(root, items, entries)
    assert items[0]["detail"]["load"] == "50 extras × 250 ms each, 16 at once ≈ 1 s, against a 1 s time limit (app/extras.py:1): no room left"
    assert json.dumps(items)


def test_a_row_whose_code_changed_is_named_when_its_old_id_is_answered(tmp_path):
    root = _change(tmp_path)
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    (root / "app/repo.py").write_text(BY_EMAIL + "\n\n" + LIST.replace("ORDER BY p.taken_at", "ORDER BY p.taken_at LIMIT 500"))
    from codecop.proofs import run as RUN
    with pytest.raises(RUN.ProveError, match="a row's id changes when its code changes. Rows of that kind now: q_"):
        proofs.prove(root, q["id"], answer=sizes((1000, 1), (10_000, 2), (100_000, 3)))


def test_context_on_a_change_wider_than_its_cap_names_the_base_instead_of_reading_every_file(tmp_path, monkeypatch):
    # a real run's first `context` read 5,866 changed files for 20 minutes: its origin/main was a month behind the branch
    from codecop import mcptools
    from codecop.proofs import items as IT
    root = _change(tmp_path)
    monkeypatch.setattr(mcptools, "CONTEXT_READS_MAX", 0)
    monkeypatch.setattr(IT, "discover", lambda *a, **k: pytest.fail("a change over the cap is not read"))
    srv = mcpserver.Server(None, None, root=root, extended=True)
    ctx = text(call(srv, "context", {"files": ["app/repo.py"]}))
    assert "changed files, so its new reads were not read here (over 0)" in ctx and "set `base` under [prove]" in ctx
    monkeypatch.undo()
    assert "were not read here" not in text(call(mcpserver.Server(None, None, root=root, extended=True), "context", {"files": ["app/repo.py"]}))


def test_a_time_range_is_how_much_data_and_the_tightest_must_fit_in_line_is_the_budget():
    # a real agent recorded its user's "time range: mostly 24 h" beside "response time: 2 s": the range read as a 24-hour
    # budget, and the query's budget was whichever line came last
    span = rules.expected_line("time range: mostly 24 h, sometimes 7 or 30 days", source="user")
    assert span["dim"] == "how_much" and span["kind"] == "time"
    assert rules.expected_line("response time: 2 s")["dim"] == "fits_in"
    assert rules.expected_line("job timeout window: 5 min")["dim"] == "fits_in", "a budget word wins over a span word"
    note = {"id": "L-1", "kind": "expect", "about": ["file:app/repo.py"], "basis": "user",
            "value": {"expected": {"item": "photos API", "kind": "api", "where": "app/repo.py",
                                   "lines": [rules.expected_line("response time: 2 s", source="user"),
                                             rules.expected_line("export: 24 h", source="user")]}}}
    got = EX.expected_for([note], {"file": "app/repo.py", "detail": {"tables": []}})
    assert got["fits_in_ms"] == 2000


def test_a_query_in_a_new_file_git_does_not_track_yet_is_a_row(tmp_path):
    # a coding agent's new files are untracked until someone runs git add: a real run's new Rust reads were no rows at all
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": BY_EMAIL}, {"app/albums.py": LIST})
    doc = proofs.what_to_prove(root)
    assert [(it["kind"], it["file"]) for it in doc["items"] if it["kind"] == "query"] == [("query", "app/albums.py")]


def test_the_ask_for_a_query_whose_growth_was_not_read_is_a_sentence(tmp_path):
    # a real pull-request comment said "Ask your user: how many the size of what grows at most?"
    root = repo(tmp_path, {"app/x.py": "A = 1\n"}, {"app/x.py": "A = 1\n"})
    it = {"kind": "query", "symbol": "keys_sql", "file": "app/x.py", "line": 1, "where": "app/x.py:1",
          "detail": {"limit": {"name": "keys_sql", "ask": True, "unit": "the size of what grows", "read": False}}}
    (m,) = [x for x in EX.missing(root, {"files": []}, [], [it]) if x["kind"] == "query"]
    assert "how many rows per call at most?" in m["line"] and "size of what grows" not in m["line"]


def test_a_per_day_count_read_over_a_stated_time_range_is_sized_by_the_whole_range():
    # a real run: "requests per tenant per day: up to 5,000,000" beside "window picked: mostly 24 h, sometimes 7 or 30 days";
    # the list read over the window held "4.3x the expected size" while a 30-day range reads 150,000,000 rows
    lines = [rules.expected_line(x, source="user") for x in (
        "requests per tenant per day: up to 5,000,000", "window picked: mostly 24 h, sometimes 7 or 30 days",
        "sessions list response: 2 s")]
    note = {"id": "L-1", "kind": "expect", "about": ["file:app/repo.py", "table:requests"], "basis": "user",
            "value": {"expected": {"item": "requests", "kind": "table", "where": "app/repo.py", "lines": lines}}}
    it = {"file": "app/repo.py", "detail": {"tables": ["requests"]}}
    got = EX.expected_for([note], it, {"grows": "requests rows per tenant_id", "table": "requests"})
    assert got["n"] == 150_000_000 and "a time range of up to 30 days = 150,000,000" in got["words"] and got["fits_in_ms"] == 2000
    note["value"]["expected"]["lines"] = [lines[0], lines[2]]       # no range stated: the day's count, as before
    assert EX.expected_for([note], it, {"grows": "requests rows per tenant_id", "table": "requests"})["n"] == 5_000_000
