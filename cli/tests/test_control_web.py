import pytest

from codecop.archmap.control_web import extract


def test_registry_and_web_env():
    source = """export const FEATURE_FLAGS = {
  enableSignIn: true, 'new-search': false,
} as const;
const size = process.env.SIZE ?? 12;
const host = import.meta.env['VITE_HOST'] || 'internal.example';
const enabled = process.env.ENABLED === 'true';
"""
    assert extract("flags.ts", source) == [
        ("flag", "enableSignIn", "on", 2), ("flag", "new-search", "off", 2),
        ("env", "SIZE", "12", 4), ("env", "VITE_HOST", "custom", 5), ("env", "ENABLED", "unknown", 6),
    ]


def test_omit_lookalikes_and_writes():
    assert extract("file.js", """
// process.env.NOT_A_READ
const message = "process.env.NOT_A_READ";
const data = {unrelated: true};
process.env.DEBUG = '1';
delete process.env.DEBUG;
const dynamic = process.env[key];
""") == []


def test_rust_env_helpers():
    assert extract("config.rs", """const URL_ENV: &str = "INVENTORY_SERVICE";
fn config() {
    let url = optional_trimmed_env(URL_ENV);
    let catalogue = optional_trimmed_env("RELEASE_URL")
        .unwrap_or_else(|| "https://releases.example.com".into());
    let debug = parse_env_bool("DEBUG", false)?;
    let limit = parse_env_number::<u32>("LIMIT", 1_000)?;
    let label = std::env::var("LABEL_KEY").ok();
    let required = env::var("HOST").expect("missing");
    let build = env!("BUILD");
}
#[cfg(test)]
mod tests { fn demo() { env::var("TEST"); } }
""") == [
        ("env", "INVENTORY_SERVICE", "unknown", 3),
        ("env", "RELEASE_URL", "custom", 4),
        ("env", "DEBUG", "off", 6), ("env", "LIMIT", "1000", 7),
        ("env", "LABEL_KEY", "unknown", 8), ("env", "HOST", "required", 9),
        ("env", "BUILD", "required", 10),
    ]


def test_never_return_string_or_sensitive_numeric_literals():
    assert extract("file.jsx", """
const pin = process.env.PIN ?? 1234;
const fallback = process.env.API_TOKEN || "abc";
""") == [("env", "PIN", "custom", 2), ("env", "API_TOKEN", "custom", 3)]


@pytest.mark.parametrize("path, source", [
    ("app.ts", "const host = process.env.HOST || 'old.example';"),
    ("app.js", "const FEATURE_FLAGS = {theme: 'old.example'};"),
    ("app.rs", 'fn f() { let h = env::var("HOST").unwrap_or_else(|_| "old.example".into()); }'),
])
def test_redacted_defaults_distinguishable_only_with_private_callback(path, source):
    changed = source.replace("old.example", "new.example")
    assert extract(path, source) == extract(path, changed)
    opaque = {"old.example": "custom1", "new.example": "custom2"}.__getitem__
    assert extract(path, source, opaque=opaque, strict=True)[0][2] == "custom1"
    assert extract(path, changed, opaque=opaque, strict=True)[0][2] == "custom2"


@pytest.mark.parametrize("path", ["bad.ts", "bad.rs"])
def test_strict_rejects_partial_tree(path):
    with pytest.raises(ValueError, match="syntax tree"):
        extract(path, "let broken = (", strict=True)
    assert extract(path, "let broken = (") == []
