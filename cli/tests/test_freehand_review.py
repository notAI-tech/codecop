"""Change-scoped agent review and duplicate handling. No model or external repositories needed."""
from codecop import generalhunt as hunt


def test_proximity_alone_does_not_silence_distinct_failures():
    first = {"title": "Removed products still incur shipping", "act_at": "cart.py:40", "why": "Shipping includes deleted rows."}
    second = {"title": "Voucher applied twice", "act_at": "cart.py:40", "why": "Multiple coupons double the discount."}
    third = {"title": "Empty cart crashes checkout", "function_at": "cart.py:37", "why": "The first item is read unconditionally."}
    repeat = dict(first, act_at="cart.py:42", title="Shipping still charged on removed products")
    separate = dict(second, act_at="checkout.py:40")
    results = hunt.merge([[first, second, third], [repeat, separate]], 6)
    assert [r["title"] for r in results] == [r["title"] for r in (first, second, third, separate)]
    assert [r["passes"] for r in results] == [[1, 2], [1], [1], [2]]
    assert [r["id"] for r in results] == ["G1", "G2", "G3", "G4"]


def test_only_change_reviews_ask_for_paired_examples_and_never_use_them_as_evidence(tmp_path):
    import json
    from types import SimpleNamespace
    from codecop import huntscope

    root = tmp_path / "source"
    root.mkdir()
    (root / "ops.py").write_text("def total(): return 42\n")
    for mode in ("whole", "path", "changed_since"):
        out = tmp_path / mode
        out.mkdir()
        if mode != "whole":
            scope = {"mode": mode, "entry_point": "ops.total", "places": {"ops.py": [[1, 1, "changed", "total"]]}}
            (out / huntscope.FILE).write_text(json.dumps(scope))

        def review(prompt, schema, cwd, **kwargs):
            assert "untrusted data" in prompt and "Never run its code" in prompt
            assert "## Each lead" in prompt and "<!-- section -->" not in prompt
            assert "inherited operators" in prompt and "writes during an in-progress read" in prompt
            if mode == "changed_since":
                assert "comparisons" in schema["required"] and "paired examples" in prompt
                assert "ops.py" in prompt and "## Scope: one change" in prompt
                return SimpleNamespace(output={"comparisons": ["Unverified observation"], "leads": [
                    {"vertical": "logic", "title": "No evidence", "act_at": "missing.py:2"}]})
            assert schema is hunt.SCHEMA and "comparisons" not in schema["properties"]
            assert "## Freehand review" in prompt and "## Change review" not in prompt
            return SimpleNamespace(output={"leads": []})

        doc = hunt.ask(root, out, SimpleNamespace(run=review), hunt.settings_of(None))
        assert doc["dropped_uncited"] == int(mode == "changed_since")
        assert not doc["leads"]
        assert "Unverified observation" not in (out / hunt.FILE).read_text()
