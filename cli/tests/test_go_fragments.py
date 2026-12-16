"""Finite Go helper branches come from the code, including empty and invalid SQL alternatives."""

import sqlite3

import pytest

from codecop.discover import discover, go
from codecop.loopbench import member_text


def _sites(root, helper, arg="f.Page, f.Skip", extra=""):
    (root / "helper.go").write_text('package data\nimport "fmt"\n' + helper)
    if extra:
        (root / "extra.go").write_text('package data\nimport "fmt"\n' + extra)
    (root / "read.go").write_text('''package data
import "database/sql"
type Filter struct { Page, Skip int }
func read(db *sql.DB, f Filter) {
    db.Query("SELECT id FROM items ORDER BY id " + suffix(''' + arg + '''))
}
''')
    return [c for c in discover(root)["call_sites"] if c["file"] == "read.go" and c["kind"] == "call"]


PAGE = '''
func suffix(size, start int) string {
    if size > 0 && start > 0 { return fmt.Sprintf("LIMIT %d OFFSET %d", size, start) }
    if size > 0 { return fmt.Sprintf("LIMIT %d", size) }
    if start > 0 { return fmt.Sprintf("OFFSET %d", start) }
    return ""
}
'''


def _tails(sites):
    return {s["sql"].partition("ORDER BY id ")[2] for s in sites}


def test_typed_fragments_survive_concatenation_and_empty_return(tmp_path):
    sites = _sites(tmp_path, PAGE)
    assert _tails(sites) == {"", "LIMIT «f.Page»", "OFFSET «f.Skip»", "LIMIT «f.Page» OFFSET «f.Skip»"}
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE items (id INTEGER)")
    for site in sites:
        assert site["resolution"] == "template"
        sql, _, why = member_text(site, "sqlite")
        assert not why and "«" not in sql
        if " OFFSET " in sql and " LIMIT " not in sql:
            # A branch the repository emits but SQLite rejects must not become a valid one.
            with pytest.raises(sqlite3.OperationalError):
                db.execute(sql)
        else:
            db.execute(sql)


@pytest.mark.parametrize(("args", "expected"), [
    ("25, 0", {"LIMIT 25"}),
    ("0, 0", {""}),
    ("f.Page, 0", {"", "LIMIT «f.Page»"}),
    ("f.Page, f.Page", {"", "LIMIT «f.Page» OFFSET «f.Page»"}),
])
def test_do_not_invent_unreachable_branches(tmp_path, args, expected):
    assert _tails(_sites(tmp_path, PAGE, args)) == expected


def test_independent_thresholds_and_static_formatting(tmp_path):
    helper = '''
func suffix(n int) string {
    if n == 2 || n >= 9 { return fmt.Sprintf("LIMIT %d", n) } else if n < 2 { return "LIMIT 1" }
    return "LIMIT 4"
}
'''
    assert _tails(_sites(tmp_path, helper, "f.Page")) == {"LIMIT «f.Page»", "LIMIT 1", "LIMIT 4"}


@pytest.mark.parametrize("body", [
    'func suffix(n any) string { return fmt.Sprintf("LIMIT %d", n) }',
    'func suffix(n string) string { return fmt.Sprintf("LIMIT %s", n) }',
    'func suffix(n int) string { if hidden() { return "" }; return fmt.Sprintf("LIMIT %d", n) }',
    'func suffix(n int) string { if n < 5 { return opaque(n) }; return fmt.Sprintf("LIMIT %d", n) }',
    'func suffix(n int) string { n++; return fmt.Sprintf("LIMIT %d", n) }',
    'func suffix(n int) string { return fmt.Sprintf("LIMIT %d", n+1) }',
    'func suffix(n int) string { return fmt.Sprintf("LIMIT %x", n) }',
])
def test_dynamic_or_untyped_helpers_stay_opaque(tmp_path, body):
    assert _tails(_sites(tmp_path, body, "f.Page")) == {"«suffix(f.Page)»"}


def test_ambiguous_helpers_and_excess_variants_remain_visible(tmp_path, monkeypatch):
    assert _tails(_sites(tmp_path, PAGE, extra=PAGE)) == {"«suffix(f.Page, f.Skip)»"}
    (tmp_path / "extra.go").unlink()
    monkeypatch.setattr(go, "DEFAULT_MAX_VARIANTS", 2)
    assert _tails(_sites(tmp_path, PAGE)) == {"«suffix(f.Page, f.Skip)»"}


def test_joined_exclusive_filters_do_not_become_impossible_statements(tmp_path):
    (tmp_path / "q.go").write_text('''package data
import ("database/sql"; "strings"; "fmt")
func read(db *sql.DB, f Filter) {
    where, args := []string{"live = 1"}, []any{}
    if f.Key != nil {
        where, args = append(where, "key = ?"), append(args, *f.Key)
    } else {
        where = append(where, "owner_id = ?")
        args = append(args, f.UserID)
    }
    db.Query("SELECT id FROM items WHERE " + strings.Join(where, " AND ") + " ORDER BY id " + suffix(f.Page, 0), args...)
}
''' + PAGE)
    calls = [s for s in discover(tmp_path)["call_sites"] if s["kind"] == "call"]
    assert len(calls) == 4
    assert _tails(calls) == {"", "LIMIT «f.Page»"}
    assert all(("owner_id = ?" in s["sql"]) != ("key = ?" in s["sql"]) for s in calls)
