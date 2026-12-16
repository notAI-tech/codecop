import pytest

from codecop.proofs import messages


def hints(root, text, line=1):
    (root / "page.tsx").write_text(text)
    return messages.hints(root, {"files": [{"path": "page.tsx", "status": "modified", "lines": [[line, line]]}]})


def test_changed_error_arm_only(tmp_path):
    text = """toast.error(error instanceof Error
        ? error.message
        : 'Unable to save. Try again.')"""
    row, = hints(tmp_path, text, 2)
    assert (row["kind"], row["line"]) == ("internal_detail", 2)
    assert not hints(tmp_path, text, 3)


@pytest.mark.parametrize("text", [
    "toast.error(err instanceof Error ? err.message : String(err))",
    "<div role='alert'>{e instanceof Error ? e.stack : 'Try again'}</div>",
])
def test_error_guard_reports_once(tmp_path, text):
    row, = hints(tmp_path, text)
    assert row["kind"] == "internal_detail"


@pytest.mark.parametrize("text", [
    "toast.error(err instanceof ApiError ? err.message : 'Could not load')",
    "toast.error(err instanceof Error ? friendly(err.message) : 'Could not load')",
    "toast.error(err instanceof Error ? error.message : 'Could not load')",
    "toast.error(fields?.length ? format(fields) : err.message)",
    "res.status(400).json({detail: err instanceof Error ? err.message : 'Bad input'})",
])
def test_leave_domain_mappings_alone(tmp_path, text):
    assert not hints(tmp_path, text)


@pytest.mark.parametrize("binding,expected", [
    ("const msg = err.message || 'Unable to export'", True),
    ("const msg = err?.message ?? 'Unable to export'", True),
    ("const msg = friendly(err.message)", False),
    ("let msg = err.message; msg = friendly(msg)", False),
])
def test_toast_description_nearby_binding(tmp_path, binding, expected):
    text = f"""try {{ send() }} catch (err) {{
        {binding}
        toast.error('Export failed', {{ description: msg }})
    }}"""
    assert bool(hints(tmp_path, text, 3)) is expected
    assert not hints(tmp_path, text, 2)


@pytest.mark.parametrize("decorator,expected", [("@SubscribeMessage('event')", True), ("", False)])
def test_socket_response_requires_a_subscription(tmp_path, decorator, expected):
    text = f"""class Events {{
      {decorator}
      handle() {{
        try {{ run() }} catch (error) {{
          const msg = error instanceof Error ? error.message : 'Failed'
          return {{event: 'reply', data: {{error: msg}}}}
        }}
      }}
    }}"""
    assert bool(hints(tmp_path, text, 6)) is expected


def test_error_fallback_nested_inside_error_guard(tmp_path):
    text = 'toast.error(err instanceof Error ? err.message ?? fallback : fallback)'
    assert hints(tmp_path, text)[0]["kind"] == "internal_detail"


def test_discriminated_message_mapping(tmp_path):
    text = 'switch (error.kind) { case "validation": toast.error(error.message); break; }'
    assert not hints(tmp_path, text)
    assert hints(tmp_path, text.replace("error.kind", "other.kind"))


@pytest.mark.parametrize("alias", [False, True])
def test_follow_imported_error_helper(tmp_path, alias):
    (tmp_path / "lib").mkdir()
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions":{"paths":{"@/*":["./lib/*"]}}}')
    helper = tmp_path / "lib" / "describe.ts"
    source = "@/describe" if alias else "./lib/describe"
    text = f'import {{ explain }} from "{source}"; toast.error(explain(err))'
    helper.write_text("export function explain(err: Error) { return err.message }")
    assert hints(tmp_path, text)[0]["kind"] == "internal_detail"
    helper.write_text("export function explain(err: Error) { return sanitize(err.message) }")
    assert not hints(tmp_path, text)
    helper.write_text("export function explain(err: Error) { function log() {return err.message} return 'Retry' }")
    assert not hints(tmp_path, text)
    helper.rename(helper.with_suffix(".bak"))
    helper.symlink_to(helper.with_suffix(".bak"))
    assert not hints(tmp_path, text)


@pytest.mark.parametrize("text,expected", [
    ('toast.error(err?.response?.data?.error || err?.message || "Cannot save")', True),
    ('toast.error(safe(err.message) || "Cannot save")', False),
    ('NextResponse.json({ error: error.message || "Cannot save" }, {status: 500})', True),
    ('NextResponse.json({ error: error.message || "Invalid name" }, {status: 400})', False),
])
def test_fallback_chain(tmp_path, text, expected):
    assert bool(hints(tmp_path, text)) is expected


def test_named_reexport_and_alias(tmp_path):
    (tmp_path / "tsconfig.json").write_text('''{ // alias
    "compilerOptions": { /* root */ "paths": {"@/*": ["./src/*"]}}}''')
    folder = tmp_path / "src" / "ui"
    folder.mkdir(parents=True)
    text = 'import { explain as msg } from "@/ui"; toast.error(msg(err))'
    barrel = folder / "index.ts"
    barrel.write_text('export { detail as explain } from "./format"')
    helper = folder / "format.ts"
    helper.write_text("export function detail(e: Error) { return e.message }")
    assert hints(tmp_path, text)[0]["kind"] == "internal_detail"
    helper.write_text("export function detail(e: Error) { return humanize(e.message) }")
    assert not hints(tmp_path, text)
    barrel.write_text('export { explain } from "./index"')
    assert not hints(tmp_path, text)


def test_extra_locations_reach_agent_within_five_suggestions(tmp_path):
    from codecop.proofs import advice
    text = "toast.error(err.message);\n" * 6
    (tmp_path / "page.tsx").write_text(text)
    rows = messages.hints(tmp_path, {"files": [{"path": "page.tsx", "status": "added"}]})
    suggestions = advice.collect({}, rows)
    assert len(suggestions) == 5
    assert "page.tsx:5, 6" in advice.lines({"review_suggestions": suggestions})[-1]
