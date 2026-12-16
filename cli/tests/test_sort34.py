"""sort-34: the logic hint reads the change against `[prove] base`; reviewed leads the reviews disagree on, and leads
never reviewed, reach the reader."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from codecop import likely, mcptools


def test_logic_hint_uses_prove_base(tmp_path, monkeypatch):
    (tmp_path / "codecop.toml").write_text('[prove]\nbase = "origin/release"\n')
    seen = {}
    from codecop.archmap import change as logic_change
    from codecop.proofs import change as CH

    def fake_base_ref(root, asked, setting=""):
        seen["setting"] = setting
        return "abc"
    monkeypatch.setattr(CH, "base_ref", fake_base_ref)
    monkeypatch.setattr(logic_change, "merge_base", lambda root, ref, _: ref)
    monkeypatch.setattr(logic_change, "diff", lambda root, base, _: "")
    monkeypatch.setattr(logic_change, "logic_lines", lambda d: 0)
    assert mcptools._logic_hint(SimpleNamespace(root=tmp_path, stage=None)) == ""
    assert seen["setting"] == "origin/release"


def _r(real="yes", worth="yes", documented="no", reason="r"):
    return {"real": real, "worth": worth, "likelihood": "common", "documented": documented, "reason": reason, "evidence": "a.py:1"}


def test_worth_a_look_needs_two_of_three_readers():
    # the hunt and the confirm review say worth doing, the sceptic says real but not worth it: worth a look
    assert likely.verdict(_r(), _r(worth="negligible", documented="deliberate"), "worth_doing") == "worth_a_look"
    # the hunt itself rated it negligible: one reader of three says worth doing, it stays negligible
    assert likely.verdict(_r(), _r(worth="negligible"), "negligible") == "negligible"
    assert likely.verdict(_r(), _r(worth="negligible")) == "negligible"
    # not real for either review: rejected, whatever the hunt said
    assert likely.verdict(_r(), _r(real="no"), "worth_doing") == "rejected"
    assert likely.verdict(_r(), _r(), "worth_doing") == "likely"


def test_same_bug_raised_several_times_is_one_look_item():
    a = {"lead": "H1", "title": "180-day read runs on every list request", "cited": ["x.go:75", "x.go:97"], "reviews": []}
    b = {"lead": "H2", "title": "the 180-day read runs on every list request uncached", "cited": ["x.go:97", "y.go:1"], "reviews": []}
    c = {"lead": "H4", "title": "two parents for one agent", "cited": ["z.go:5"], "reviews": []}
    out = likely.merge_looks([a, b, c])
    assert [i["lead"] for i in out] == ["H1", "H4"] and out[0]["also"] == ["H2"]


def test_comment_counts_look_and_not_reviewed(tmp_path):
    from codecop import prcomment
    from codecop.cicmd import on_lines
    eng = tmp_path / "e"
    eng.mkdir()
    (eng / "hunt.json").write_text("{}")
    (eng / "likely.json").write_text(json.dumps({"items": [], "look": [
        {"lead": "H1", "verdict": "worth_a_look", "file": "x.go", "line": 75, "cited": ["x.go:75"], "title": "t", "reviews": []}],
        "held": [{"lead": "G9", "verdict": "not_reviewed", "file": "x.go", "line": 80, "cited": ["x.go:80"], "title": "u",
                  "why": "not asked yet (no agent or no money left)"},
                 {"lead": "H7", "verdict": "not_reviewed", "file": "other.go", "line": 1, "cited": ["other.go:1"], "title": "v"}]}))
    lines = {"x.go": [(70, 90)]}
    look = prcomment.look_rows(tmp_path, lines, on_lines)
    unrev = prcomment.unreviewed_rows(tmp_path, lines, on_lines)
    assert [x["lead"] for x in look] == ["H1"] and [x["lead"] for x in unrev] == ["G9"]
    line = prcomment.look_line(look, unrev + [{"lead": "f1", "why": "budget"}])
    assert "1 worth a look" in line and "2 leads not reviewed: budget" in line
    from codecop.cicmd import headline
    assert headline([{"new": [], "worse": []}]).endswith("No new findings")
    assert prcomment.head_with(headline([{"new": [], "worse": []}]), look, 2) == "### CodeCop · 1 worth a look · 2 not reviewed"


def test_two_tenant_run_names_schema_tables_in_its_own_schema():
    from codecop.proofs import twotenant as T
    defs = [{"name": "app.lifecycle"}, {"name": "users"}]
    sql = 'SELECT * FROM app.lifecycle l JOIN "app"."lifecycle" x ON true JOIN users u ON true WHERE l.app_id = 1'
    out = T.in_own_schema(sql, defs)
    assert out == (f'SELECT * FROM {T.SCHEMA}."lifecycle" l JOIN {T.SCHEMA}."lifecycle" x ON true JOIN users u ON true '
                   "WHERE l.app_id = 1")
