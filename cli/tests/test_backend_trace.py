import subprocess

from codecop.proofs import backend_trace


def fixture(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "lib.rs").write_text("""use crate::billing::{self as api};
async fn totals() { api::read().await }
""")
    (root / "billing").mkdir()
    (root / "billing/mod.rs").write_text("pub use report::{read};")
    (root / "billing/report.rs").write_text("""const MAIN: &str = include_str!("../main.sql");
const OTHER: &str = include_str!("../other.sql");
fn format(row: Row) -> Output {
    Output { duration_ms: (row.last_us - row.first_us).max(0) / 1000 }
}
pub async fn read() {
    let enabled = match filter.group {
        Some(Mode::Extra) => true,
        None => filter.extra,
        Some(_) => false,
    };
    let alternative = async {
        if !enabled { return None; }
        db.query(OTHER)
    };
    db.query(MAIN).map(|row| format(row))
}""")
    (root / "main.sql").write_text("""WITH rows AS (
    SELECT *
    FROM orders
)
SELECT
    min(created) AS first_us,
    max(created + delay * 1000) AS last_us,
    sum(cost) AS unrelated
FROM rows""")
    (root / "other.sql").write_text("SELECT\n max(created) AS last_us\n FROM alternate")


def test_trace_reexports_and_columns(tmp_path):
    fixture(tmp_path)
    with backend_trace.scope():
        rows = backend_trace.trace(tmp_path, "lib.rs", 2, ["rows[].durationMs"], options=["group=basic"])
        assert [(r["file"], r["line"]) for r in rows if r["kind"] == "calculation"] == [("billing/report.rs", 4)]
        assert [r["label"] for r in rows if r["kind"] == "table"] == ["orders"]
        assert [r["label"] for r in rows if r["kind"] == "column"] == [
            "first_us ← min(created)", "last_us ← max(created + delay * 1000)"]
        assert all(r["confidence"] == "inferred" for r in rows if r["kind"] in ("column", "table"))
        alternate = backend_trace.trace(tmp_path, "lib.rs", 2, ["durationMs"], options=["group=extra"])
        assert "alternate" in [r["label"] for r in alternate]
        assert len(backend_trace.trace(tmp_path, "lib.rs", 2, ["unknown"])) == 1


def test_scope_does_not_keep_stale_or_external_sql(tmp_path):
    fixture(tmp_path)
    with backend_trace.scope():
        assert len(backend_trace.trace(tmp_path, "lib.rs", 2, ["durationMs"])) > 1
    (tmp_path / "main.sql").unlink()
    (tmp_path / "main.sql").symlink_to(tmp_path / "other.sql")
    with backend_trace.scope():
        assert len(backend_trace.trace(tmp_path, "lib.rs", 2, ["durationMs"], options=["group=basic"])) == 1
        assert not backend_trace.trace(tmp_path, "../outside.rs", 2, ["durationMs"])
        assert not backend_trace.trace(tmp_path, "lib.rs", 1, ["durationMs"])


def test_inline_sql_omits_literals(tmp_path):
    fixture(tmp_path)
    (tmp_path / "main.sql").write_text("SELECT min(created) AS first_us, max(created) AS last_us FROM invoices WHERE city='private'")
    rows = backend_trace.trace(tmp_path, "lib.rs", 2, ["durationMs"], options=["group=basic"])
    assert [r["label"] for r in rows if r["kind"] == "table"] == ["invoices"]
    assert "private" not in str(rows)


def test_map_accumulator_is_cited_without_exposing_literals(tmp_path):
    fixture(tmp_path)
    (tmp_path / "lib.rs").write_text("""const READ: &str = include_str!("main.sql");
fn report() {
    let row = db.query(READ);
    *totals.vendors.entry(row.vendor.clone()).or_default() += row.purchases;
    result.favorite = ranked(&totals.vendors, 1, false).first();
}""")
    (tmp_path / "main.sql").write_text("""SELECT
    lower(shop) AS vendor,
    count() AS purchases
FROM receipts
WHERE payment = 'private fixture'
GROUP BY vendor""")
    rows = backend_trace.trace(tmp_path, "lib.rs", 2, ["favorite"])
    assert [s["line"] for s in rows if s["kind"] == "calculation"] == [4, 5]
    assert "private fixture" not in str(rows)
    assert [s["label"] for s in rows if s["kind"] == "clause"] == ["WHERE", "GROUP BY vendor"]


def test_named_fragment_requires_marker_and_linked_helper(tmp_path):
    fixture(tmp_path)
    (tmp_path / "lib.rs").write_text('''const MARKER: &str = "ACCOUNT";
const NAME: &str = "lower(profile.label)";
static FRAGMENT: LazyLock<String> = LazyLock::new(|| format!("{NAME} AS account"));
fn compose(sql: &str) -> String { sql.replace(MARKER, &FRAGMENT) }
static DATA: LazyLock<String> = LazyLock::new(|| compose(include_str!("main.sql")));
fn report() {
    let row = db.query(DATA);
    Result { account: row.account, amount: row.amount }
}''')
    sql = tmp_path / "main.sql"
    sql.write_text("SELECT\n ACCOUNT,\n sum(price) AS amount\nFROM orders")
    rows = backend_trace.trace(tmp_path, "lib.rs", 6, ["account", "amount"])
    assert ("NAME ← profile.label", 2) in [(r["label"], r["line"]) for r in rows]
    sql.write_text("SELECT\n OTHER,\n sum(price) AS amount\nFROM orders")
    rows = backend_trace.trace(tmp_path, "lib.rs", 6, ["account", "amount"])
    assert not any("profile.label" in r["label"] for r in rows)
