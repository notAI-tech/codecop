"""The cap on a loop's call paths (kinds/scale/longrun.input_cap) on a call tree with many paths: each function's code
is read once however many paths and loops hold it. Reading it again per path and per loop made a full scan's report
stage (context.json, one input_cap per loop) take most of an hour on a large repository. Names are invented."""

from __future__ import annotations

from codecop.kinds.scale import longrun


def _tree(root, width: int = 6) -> None:
    """handlers h0..h{width-1} each call mid0..mid{width-1}; each mid calls load(), whose loop is the one asked about;
    load refuses more than MAX_ROWS rows, so every path is capped."""
    app = root / "app"
    app.mkdir()
    lines = ["MAX_ROWS = 500\n",
             "def load(rows):\n    if len(rows) > MAX_ROWS:\n        raise ValueError('too many')\n    for r in rows:\n        print(r)\n"]
    lines += [f"def mid{j}(rows):\n    helper{j}()\n    return load(rows)\n\ndef helper{j}():\n    return {j}\n" for j in range(width)]
    lines += [f"def h{i}(rows):\n" + "".join(f"    mid{j}(rows)\n" for j in range(width)) for i in range(width)]
    (app / "svc.py").write_text("\n".join(lines))


def test_each_function_on_the_paths_is_read_once(tmp_path, monkeypatch):
    _tree(tmp_path)
    reads: list = []
    real = longrun._code_of
    monkeypatch.setattr(longrun, "_code_of", lambda root, rel, a, b: reads.append((rel, a, b)) or real(root, rel, a, b))
    text = (tmp_path / "app" / "svc.py").read_text().splitlines()
    loop = {"file": "app/svc.py", "line": next(i for i, x in enumerate(text, 1) if "for r in rows" in x), "function": "load"}
    state: dict = {}
    got = longrun.input_cap(tmp_path, loop, state)
    assert got and got["rows"] == 500
    assert len(reads) == len(set(reads)), "a function's code was read more than once"
    again = longrun.input_cap(tmp_path, {**loop}, state)       # the next loop on the same paths reads nothing again
    assert again == got and len(reads) == len(set(reads))


def test_a_called_function_is_found_by_its_bare_name_or_by_self_never_by_its_def(tmp_path):
    (tmp_path / "m.py").write_text(
        "class A:\n    def run(self):\n        self.step()\n        go(1)\n    def step(self):\n        return 1\n"
        "def go(x):\n    return x\ndef other():\n    return 2\ndef obj_call(o):\n    return o.other()\n")
    py = longrun.PyIndex(tmp_path, {})
    spans = longrun._spans(tmp_path, [{"path": ["m.py:2-4 run"]}], py)
    names = {f["name"] for (rel, a, b) in spans for f in py.fns["m.py"] if f["start"] == a}
    assert names == {"run", "step", "go"}
    spans = longrun._spans(tmp_path, [{"path": ["m.py:11-12 obj_call"]}], py)
    assert [s[1] for s in spans] == [11]             # o.other() is another object's method, not the module's other()
