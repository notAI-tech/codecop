"""General proof routing, bounded observations and large workspace staging."""
import base64
import json
import random

import pytest

from codecop import compiled, exec as X, generalhunt, generalpackage, generalprove


@pytest.mark.parametrize("file,lang", [("src/lib.rs", "rust"), ("src/main/java/Example.java", "java")])
def test_package_only_route(file, lang, tmp_path, monkeypatch):
    (tmp_path / "inventory.json").write_text(json.dumps({"entry_points": [{"file": file}]}))
    lead = {"id": "G1", "function_at": file + ":1", "vertical": "logic", "proof_route": "pure_function"}
    assert generalprove.has_route(tmp_path)
    assert generalprove.engine_of(lead, {}) == lang
    assert "```" + lang in generalprove.spec_text({"file": file, "driver": "scenario"})
    assert generalprove.build(tmp_path, {"file": file, "names": ["f"], "route": "pure_function"}, {})[1]
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "snippets")
    result = generalprove.prove_one(lead, tmp_path, tmp_path / "out", None, None, generalhunt.settings_of(None), None)
    assert result["verdict"] == "could_not_build" and "functions" in result["why"]
    assert not result.get("calls")
    ex = X.Exec(tmp_path, None)
    assert not ex.run(op="diff_pair", plan={"package": True}, lang=lang, snippet="", imports=[], package_base=".")["ok"]
    assert ex.runs == 0


def test_compiled_protocol():
    def read(*values, code=0):
        data = b"unrelated message\n" + b"".join(b"@@CC_OBS@@ abc " + base64.b64encode(x) + b"\n" for x in values)
        return compiled.read(data, "abc", {"inputs": [{}], "text_chars": 100}, code, 1000)

    assert read(b"false", b"false")["data"]["examples"][0]["old"]["text"] == "false"
    assert read(b"0", b"1")["code"] == "not_deterministic"
    assert not read(b"0")["ok"]
    assert not read(b"NaN", b"NaN")["ok"]
    assert not read(b"invalid", b"invalid")["ok"]
    assert not read(b"0", b"0", code=43)["ok"]


@pytest.mark.sandbox
def test_large_package_source_transport(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "0")
    # Incompressible input exceeds the single invocation limit on macOS.
    value = base64.b64encode(random.Random(19).randbytes(700000)).decode()
    (root / "app.py").write_text(f"payload = {value!r}\ndef f(i): return payload[i]")
    ex = X.Exec(root, tmp_path / "out")
    lead = {"id": "G1", "function_at": "app.py:2"}
    answer = {"file": "app.py", "driver": "from app import f\ndef scenario(case): return f(case)",
              "cases": [{"case": "0", "expected": json.dumps(value[0])}, {"case": "1", "control": True}]}
    _, problems, result = generalpackage.run(ex, root, lead, answer, {"general_max_cases": 5})
    assert not problems and result["ok"], (problems, result)
    assert [r["before"] for r in result["rows"]] == list(value[:2])
    record = json.loads((ex.out_dir / X.AUDIT_FILE).read_text())
    assert "source:/input:ro" in record["mounts"]
