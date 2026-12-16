from codecop.discover import discover


def test_conditional_table_selector(tmp_path):
    (tmp_path / "store.ts").write_text("""
export function source(): string { return archived() ? 'archived_records' : 'live_records'; }
function read(id: number) {
    const table = source();
    return db.get(`SELECT id FROM ${table} WHERE id = ?`, id);
}
db.run(`DELETE FROM ${demo ? 'drafts' : 'notes'} WHERE id = ?`, id);
const bucket = historical ? 'historical_prices' : 'current_prices';
db.all(`SELECT * FROM ${bucket}`);
""")
    rows = discover(tmp_path)["call_sites"]
    assert {s["sql"] for s in rows} == {
        "SELECT id FROM archived_records WHERE id = ?", "SELECT id FROM live_records WHERE id = ?",
        "DELETE FROM drafts WHERE id = ?", "DELETE FROM notes WHERE id = ?",
        "SELECT * FROM historical_prices", "SELECT * FROM current_prices",
    }
    assert len(rows) == 6
    assert all(s["resolution"] == "template" for s in rows)


def test_dont_choose_a_table_from_incomplete_evidence(tmp_path):
    (tmp_path / "store.ts").write_text("""
function choose() { if (x) return dynamic(); return old ? 'old' : 'new'; }
function source() { return x ? 'a' : 'b'; }
function read(source) { return db.get(`SELECT id FROM ${source()}`); }
db.get(`SELECT * FROM ${choose()}`);
const current = foo ? 'known_table' : lookup();
db.get(`SELECT id FROM ${current}`);
sql`SELECT id FROM ${source()}`;
db.run(`UPDATE ${source()} SET ${column} = ?`, value);
""")
    rows = discover(tmp_path)["call_sites"]
    assert len(rows) == 5
    assert all("«" in s["sql"] for s in rows)


def test_list_marker_requires_wrapper_evidence(tmp_path):
    (tmp_path / "db.ts").write_text(r"""
class Store {
    manyRows(query: string, ids: number[]) {
        let i = 1;
        const names = ids.map(() => `:arg${i++}`).join(",");
        const expanded = query.replace(/\?\?\?/g, names);
        return this.db.prepare(expanded).all();
    }
    manyValues(query: string, ids: number[]) {
        const text = ids.join(',');
        return this.db.prepare(query.replace('???', text));
    }
    manyPrepared(query: string, ids: number[]) {
        return this.db.prepare(query.replace('???', ids.map(() => '?').join(', ')));
    }
}
store.manyRows("SELECT * FROM a WHERE id IN (???)", ids);
store.manyValues("SELECT * FROM b WHERE id IN (???)", ids);
store.manyPrepared("DELETE FROM c WHERE id IN (???)", ids);
db.prepare("SELECT * FROM d WHERE id IN (???)");
""")
    rows = [s for s in discover(tmp_path)["call_sites"] if s.get("sql")]
    assert [s["sql"] for s in rows] == [
        "SELECT * FROM a WHERE id IN (?)", "SELECT * FROM b WHERE id IN (???)",
        "DELETE FROM c WHERE id IN (?)", "SELECT * FROM d WHERE id IN (???)",
    ]
    assert "???" in rows[0]["expr"] and rows[0]["resolution"] == "template"


def test_do_not_apply_conflicting_wrapper_conventions(tmp_path):
    (tmp_path / "one.ts").write_text("""
function readMany(query, ids) {
    return db.prepare(query.replace('???', ids.map(() => '?').join(',')));
}
""")
    (tmp_path / "two.ts").write_text("""
function readMany(query) {
    return db.prepare(query);
}
readMany('SELECT * FROM events WHERE id IN (???)');
""")
    rows = [s for s in discover(tmp_path)["call_sites"] if s.get("sql")]
    assert [s["sql"] for s in rows] == ["SELECT * FROM events WHERE id IN (???)"]


def test_spec_directory_is_test_code(tmp_path):
    for directory in ("spec", "special"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "helpers.ts").write_text('db.query("SELECT * FROM items");')
    rows = discover(tmp_path)["call_sites"]
    assert {s["file"]: s["is_test"] for s in rows} == {"spec/helpers.ts": True, "special/helpers.ts": False}
