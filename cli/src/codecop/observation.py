"""Compare the JSON observations made by scenario runs."""

from __future__ import annotations


def same(actual, expected) -> bool:
    """Preserve JSON types recursively. A boolean is distinct from a numeric flag."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(same(v, expected[k]) for k, v in actual.items())
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(same(a, b) for a, b in zip(actual, expected))
    return actual == expected
