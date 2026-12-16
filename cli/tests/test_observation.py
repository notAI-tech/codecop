import pytest

from codecop.observation import same


@pytest.mark.parametrize("actual, expected, matches", [
    (True, 1, False), (False, 0.0, False), (0.0, 0, True), (None, False, False),
    ({"rows": [{"id": 1}]}, {"rows": [{"id": True}]}, False),
    ([1, 2], [2, 1], False), ([1], [1, 2], False),
    ({"a": [False], "b": None}, {"b": None, "a": [False]}, True),
])
def test_observation(actual, expected, matches):
    assert same(actual, expected) is matches
    assert same(expected, actual) is matches


def test_measure_distinguishes_flags_in_triggers_and_controls():
    from codecop.generalprove import measure

    class Exec:
        def run(self, **kwargs):
            values = ("True", "0") if kwargs["ref"].endswith(":after") else ("1", "False")
            examples = [{"i": i, "old": {"text": value}} for i, value in enumerate(values)]
            return {"ok": True, "result": {"data": {"examples": examples}}}

    built = {"lang": "python", "old": "old", "new": "new", "imports": []}
    cases = [{"case": "true", "expected": "true"}, {"case": "false", "expected": "false", "control": True}]
    verdict = measure(Exec(), built, cases, "check")["verdict"]
    assert verdict["bug_shown"] and verdict["fixed"]
    assert verdict["controls_changed"] == 1 and not verdict["proven"]
