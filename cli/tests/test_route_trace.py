import subprocess

import pytest

from codecop.proofs.route_trace import resolve


@pytest.fixture
def root(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_multiline_attribute_registration_and_missing_routes(root):
    (root / "routes.rs").write_text('''fn router() { Router::new().routes(routes!(orders)); }
#[utoipa::path(
    get,
    path = "/api/orders",
    responses((status=200, description="sales"))
)]
pub async fn orders() {}
// #[utoipa::path(get, path = "/api/missing")]
fn other() {}
''')
    result = resolve(root, ["/api/orders", "/api/missing", "/orders", "/api/order"])
    assert result["/api/orders"] == [
        dict(kind="route", file="routes.rs", line=4, label="GET /api/orders", confidence="linked"),
        dict(kind="handler", file="routes.rs", line=7, label="orders", confidence="linked"),
    ]
    assert not any(result[r] for r in ("/api/missing", "/orders", "/api/order"))


def test_ambiguous_and_unregistered(root):
    path = "/api/reports"
    (root / "reports.rs").write_text('''#[utoipa::path(get, path = "/api/reports")]
fn report() {}
''')
    assert [r["confidence"] for r in resolve(root, [path])[path]] == ["inferred", "inferred"]
    (root / "save.rs").write_text('''#[utoipa::path(post, path = "/api/reports")]
fn save() {}
''')
    assert resolve(root, [path]) == {path: []}


def test_axum_handler_and_ignored_file(root):
    (root / ".gitignore").write_text("ignored.rs\n")
    (root / "ignored.rs").write_text('#[utoipa::path(get, path = "/sales")]\nfn wrong() {}')
    (root / "app.rs").write_text('''fn routes() {
    Router::new().route("/sales", get(sales))
}
async fn sales() {}
''')
    steps = resolve(root, ["/sales"])["/sales"]
    assert [(s["kind"], s["file"], s["line"]) for s in steps] == [
        ("route", "app.rs", 2), ("handler", "app.rs", 4)]
