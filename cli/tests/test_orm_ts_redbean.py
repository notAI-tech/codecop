from codecop.discover import discover


def test_redbean_static_reads_and_raw_sql(tmp_path):
    (tmp_path / "store.ts").write_text("""
import { R as store } from 'redbean-node';
const order = 'ORDER BY name';
store.findAll('group', order);
store.find('items', 'enabled = ? ORDER BY id', [true]);
store.findOne('items', 'owner = ?', [userId]);
store.count('items', 'active = 1');
store.count('items', '', [], false);
store.load('items', id);
store.exec('DELETE FROM items WHERE id = ?', [id]);
""")
    inv = discover(tmp_path)
    assert [s["sql"] for s in inv["call_sites"]] == [
        'SELECT * FROM "group" WHERE 1=1 ORDER BY name',
        'SELECT * FROM "items" WHERE enabled = ? ORDER BY id',
        'SELECT * FROM "items" WHERE owner = ? LIMIT 1',
        'SELECT COUNT(*) FROM "items" WHERE active = 1 LIMIT 1',
        'SELECT COUNT(*) FROM "items"',
        'SELECT * FROM "items" WHERE id = ? LIMIT 1',
        'DELETE FROM items WHERE id = ?',
    ]


def test_redbean_skips_dynamic_and_unrelated_calls(tmp_path):
    (tmp_path / "store.js").write_text("""
const {R} = require('redbean-node');
R.findAll("accounts");
R.findOne(name, "id = ?", [id]);
R.find("accounts", filter);
R.find("accounts", "?? = ?", [column, value]);
others.findOne('accounts');
function local(R) { R.findOne("accounts", "id = 1"); }
function shadow() { const R = other; R.findAll("accounts"); }
""")
    (tmp_path / "other.js").write_text('const {R} = require("another"); R.load("accounts", id);')
    inv = discover(tmp_path)
    assert [s["sql"] for s in inv["call_sites"]] == ['SELECT * FROM "accounts" WHERE 1=1']
    lib = inv["summary"]["orm"]["libraries"]["redbean-node"]
    assert (lib["calls_seen"], lib["translated"], lib["not_translated"]) == (4, 1, 3)
