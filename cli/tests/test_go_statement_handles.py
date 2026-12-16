from codecop.discover import discover


def test_prepared_statement_uses_are_not_independent_sql(tmp_path):
    src = '''package store
import "github.com/jmoiron/sqlx"

func Save(ctx context.Context, db *sqlx.DB, values []int) {
    handle, err := db.PreparexContext(ctx, "UPDATE items SET active=1 WHERE id=?")
    if err != nil {
        return
    }
    defer handle.Close()
    alias := handle
    for _, value := range values {
        alias.ExecContext(ctx, value)
    }
    handle.ExecContext(ctx, "SELECT * FROM bogus")
}
'''
    (tmp_path / "db.go").write_text(src)
    inv = discover(tmp_path)
    site, = inv["call_sites"]
    assert site["line"] == 5 and site["in_loop"]
    assert site["built"]["execution_lines"] == [12, 14]
    assert not inv["probes"]["missed"]


def test_reassigned_and_shadowed_handles_are_independent(tmp_path):
    (tmp_path / "db.go").write_text('''package store
import "database/sql"
func Load(db *sql.DB, other Runner) {
    stmt, _ := db.Prepare("SELECT id FROM things")
    {
        stmt := other
        stmt.Query("SELECT id FROM tags")
    }
    stmt.Query()
    stmt = other
    stmt.Query("SELECT id FROM people")
}
''')
    inv = discover(tmp_path)
    assert [s["sql"] for s in inv["call_sites"]] == [
        "SELECT id FROM things", "SELECT id FROM tags", "SELECT id FROM people"
    ]
    assert inv["call_sites"][0]["built"]["execution_lines"] == [9]


def test_portable_builders_on_dialect_specific_receivers_stay_on_their_driver(tmp_path):
    from codecop.retarget import retarget

    (tmp_path / "drivers.go").write_text('''package store
import (
    "github.com/jmoiron/sqlx"
    sq "github.com/Masterminds/squirrel"
)
func open(ctx context.Context) {
    sqlx.ConnectContext(ctx, "mysql", dsn)
    sqlx.ConnectContext(ctx, "postgres", dsn)
}
type MySQLDatabase struct{}
type PGDatabase struct{}
type PGMySQLDatabase struct{}
type Store struct{}
func (s MySQLDatabase) a() { sq.Select("id").From("items").ToSql() }
func (s PGDatabase) b() { sq.Select("id").From("items").ToSql() }
func (s PGMySQLDatabase) c() { sq.Select("id").From("items").ToSql() }
func (s Store) d() { sq.Select("id").From("items").ToSql() }
''')
    inv = discover(tmp_path)
    retarget(inv, "sqlite")
    drivers = {s["line"]: (s["engine"], s["engine_basis"]) for s in inv["call_sites"] if s.get("orm")}
    assert drivers[14] == ("mysql", "receiver")
    assert drivers[15] == ("postgres", "receiver")
    assert drivers[16] == drivers[17] and drivers[16][1] != "receiver"


def test_configurable_sql_store_accepts_shared_numbered_binds_only(tmp_path):
    from codecop.retarget import retarget

    (tmp_path / "shared.go").write_text('''package store
import (
    "database/sql"
    _ "github.com/lib/pq"
    _ "modernc.org/sqlite"
)
type Repo struct { db *sql.DB; other *sql.DB }
func New(driver, path string) (*Repo, error) {
    repo := &Repo{}
    var err error
    repo.db, err = sql.Open(driver, path)
    return repo, err
}
func (r *Repo) Save(tx *sql.Tx) {
    r.db.Query("SELECT id FROM people WHERE id = $1", 1)
    tx.Exec("INSERT INTO people(id) VALUES ($1) ON CONFLICT(id) DO NOTHING RETURNING id", 2)
    local, _ := r.db.Begin()
    local.Exec("DELETE FROM people WHERE id = $1", 3)
    r.db.Query("SELECT id FROM people WHERE id = $1::int", 4)
    tx.Query("SELECT id FROM people WHERE name ILIKE $1", "x")
    r.other.Query("SELECT id FROM people WHERE id = $1", 5)
    unrelated, _ := r.other.Begin()
    unrelated.Query("SELECT id FROM people WHERE id = $1", 6)
}
func other(tx *sql.Tx) { tx.Query("SELECT id FROM people WHERE id = $1", 7) }
''')
    inv = discover(tmp_path)
    sites = inv["call_sites"]
    assert len(sites) == 8 and all(s["engine"] == "postgres" for s in sites)
    assert not retarget(inv, "mysql")["moved"]
    assert retarget(inv, "sqlite")["moved"] == 3
    assert [s["line"] for s in sites if s["engine"] == "sqlite"] == [15, 16, 18]
    assert all(s.get("engine_retargeted_from") == "postgres" for s in sites[:3])


def test_driver_imports_alone_do_not_make_numbered_binds_portable(tmp_path):
    from codecop.retarget import retarget

    (tmp_path / "fixed.go").write_text('''package store
import (
    "database/sql"
    _ "github.com/lib/pq"
    _ "modernc.org/sqlite"
)
type Repo struct { db *sql.DB }
func New(driver, path string) *Repo {
    repo := &Repo{}
    repo.db, _ = sql.Open("postgres", path)
    return repo
}
func (r *Repo) Read() { r.db.Query("SELECT id FROM people WHERE id = $1", 1) }
''')
    inv = discover(tmp_path)
    assert not retarget(inv, "sqlite")["moved"]
    assert inv["call_sites"][0]["engine"] == "postgres"


def test_dynamic_list_suffix_keeps_prefix_and_runtime_marker(tmp_path):
    (tmp_path / "db.go").write_text('''package store
import ("database/sql"; "fmt")
func search(db *sql.DB, ids []int) {
    q := "SELECT item FROM items WHERE id IN ("
    for i := range ids { q += fmt.Sprintf("$%d,", i+1) }
    q = q[:len(q)-1] + ")"
    db.Query(q)
}
''')
    site, = discover(tmp_path)["call_sites"]
    assert site["sql"].startswith("SELECT item FROM items WHERE id IN ($«")
    assert site["sql"].endswith("»)") and site["resolution"] == "template"


def test_slice_does_not_strip_unknown_suffix_or_another_strings_length(tmp_path):
    (tmp_path / "db.go").write_text('''package store
import "database/sql"
func search(db *sql.DB, other string) {
    q := "SELECT item FROM items WHERE id IN (?,"
    db.Query(q[:len(other)-1] + ")")
    db.Query(q[:len(q)-2] + ")")
}
''')
    assert not any((s.get("sql") or "").startswith("SELECT item") for s in discover(tmp_path)["call_sites"])
