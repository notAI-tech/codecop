import subprocess

import pytest

from codecop.proofs import change, messages


def review(root, file, text, **kw):
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return messages.hints(root, {"files": [{"path": file, "status": "added", **kw}]})


@pytest.mark.parametrize("file,text", [
    ("api.py", "raise HTTPException(status_code=500, detail=str(exc))"),
    ("api.py", "return jsonify(error=f'private text {exc}')"),
    ("api.py", "return JSONResponse(content={'error': traceback.format_exc()})"),
    ("api.ts", "return res.status(500).json({message: err.message})"),
    ("api.js", "return NextResponse.json({ error: error.stack })"),
    ("page.tsx", '<div role="alert">{e.message}</div>'),
    ("page.jsx", "toast.error(`private text ${error.message}`)"),
])
def test_diagnostic(file, text, tmp_path):
    row, = review(tmp_path, file, text)
    assert row["kind"] == "internal_detail" and row["file"] == file and row["line"] == 1
    assert "private logs" in row["do"] and "private text" not in str(row)


@pytest.mark.parametrize("file,text", [
    ("api.py", 'raise HTTPException(500, "Internal server error")'),
    ("api.js", 'res.send("Something went wrong.")'),
    ("page.tsx", '<Alert severity="warning">Oops!</Alert>'),
    ("page.js", 'toast.warning("Warning")'),
    ("page.ts", 'setError("An error occurred")'),
])
def test_generic(file, text, tmp_path):
    row, = review(tmp_path, file, text)
    assert row["kind"] == "generic_message" and "next" in row["do"]


@pytest.mark.parametrize("file,text", [
    ("app.py", 'logger.error(str(exc))\nraise Exception("Error")'),
    ("page.ts", 'console.error(err.message); setError("error", { type: "required" });'),
    ("page.ts", 'toast.error(t("error")); toast.error("Export failed. Check your connection and retry.")'),
    ("page.js", '// toast.error("Oops")\nconst example = \'alert("Oops")\''),
    ("page.tsx", '<Alert><strong>Warning</strong>Check the name.</Alert>'),
    ("api.py", 'return jsonify({"code":"error","message":public_message(exc)})'),
    ("app.test.ts", 'toast.error(err.message)'),
    ("vendor/page.ts", 'toast.error(err.message)'),
    ("tests/app.py", 'return jsonify(error=str(exc))'),
])
def test_no_noise(file, text, tmp_path):
    assert not review(tmp_path, file, text)


def test_changed_values_only(tmp_path):
    text = 'toast.error("Oops")\nres.status(500).json({\n error: err.message\n})'
    row, = review(tmp_path, "app.ts", text, status="modified", lines=[[3, 3]])
    assert row["line"] == 3
    assert not review(tmp_path, "app.ts", text, status="modified", lines=[[2, 2]])


def test_deletion_anchor(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=tmp_path, check=True)
    git("init", "-q")
    path = tmp_path / "app.js"
    path.write_text('toast.error("Error")\nremoveMe()\n')
    git("add", "app.js")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    path.write_text('toast.error("Error")\n')
    assert not messages.hints(tmp_path, change.read(tmp_path, "HEAD"))


def test_symlink(tmp_path):
    (tmp_path / "source").write_text("toast.error(err.message)")
    (tmp_path / "app.js").symlink_to(tmp_path / "source")
    assert not messages.hints(tmp_path, {"files": [{"path": "app.js", "status": "added"}]})


def test_mapped_and_unhandled_errors(tmp_path):
    text = """
    if (err instanceof PublicError) return c.json({error: err.message}, 400);
    c.json({error: err.stack}, 403);
    c.json({error: err.message}, 500);
    c.json({error: 'Internal server error', code: 'internal_error'}, 500);
    toast.error('Something went wrong. Please try again.');
    """
    rows = review(tmp_path, "app.ts", text)
    assert [(r["line"], r["kind"]) for r in rows] == [
        (3, "internal_detail"), (4, "internal_detail"), (5, "generic_message"), (6, "generic_message")]


def test_malformed_and_bounded(tmp_path):
    (tmp_path / "app.ts").write_bytes(b"// \xff\n" + b"alert('Error')\n" * 8 + b"alert(err.stack)")
    rows = messages.hints(tmp_path, {"files": [{"path": "app.ts", "status": "added"}]})
    assert len(rows) == 5 and rows[0]["kind"] == "internal_detail"


def test_literal_diagnostics_stay_private(tmp_path):
    row, = review(tmp_path, "app.ts", 'alert("SQLSTATE[12345] private text")')
    assert row["kind"] == "internal_detail" and "SQLSTATE" not in str(row)


def test_typed_validation_is_different_from_failing_request(tmp_path):
    text = """try:
    validate()
except ValueError as e:
    raise HTTPException(status_code=400, detail=str(e))
except InvalidInputError as e:
    raise HTTPException(422, str(e))
except ValidationError as e:
    raise HTTPException(500, detail=str(e))
except Exception as exc:
    raise HTTPException(400, detail=str(exc))
"""
    assert [r["line"] for r in review(tmp_path, "app.py", text)] == [8, 10]


def test_structured_toasts(tmp_path):
    text = """
    toaster.create({title: "Could not save", description: err.message, type: "error"});
    toast({title: "Warning", status: "warning"});
    toast({title: "Warning", status: "warning", description: "You have unsaved changes. Save before closing."});
    toast({title: "Error", status: "info"});
    showErrorToast({error, fallbackTitle: "Could not save"});
    """
    assert [(r["line"], r["kind"]) for r in review(tmp_path, "app.tsx", text)] == [
        (2, "internal_detail"), (3, "generic_message")]
