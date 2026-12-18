import pytest

from codecop.archmap.control_python import extract


def test_environment_reads_and_writes():
    text = """import os as sys_os
from os import environ, getenv as read
LIMIT = 15
NAME = "MONITOR_ENABLED"
sys_os.environ["SKIP"] = "123"
del environ["SKIP"]
print(environ["HOST"])
read("LIMIT", default=LIMIT)
_bool(sys_os.environ if env is None else env, NAME, True)
_bool_env("MONITOR_ENABLED", False)
environ.get("REGION")
sys_os.getenv("NOT_LITERAL_" + option)
"""
    assert extract("worker.py", text) == [
        ("env", "HOST", "required", 7),
        ("env", "LIMIT", "15", 8),
        ("env", "MONITOR_ENABLED", "on", 9),
        ("env", "MONITOR_ENABLED", "off", 10),
        ("env", "REGION", "unknown", 11),
    ]


def test_prefix_helpers_and_flag_registry():
    text = """import os
def _limit(name, default):
    return max(1, int(os.getenv("HOOK_" + name, default)))
n = _limit("MAX_RECORDS", 50_000)
size = _limit("MAX_BYTES", 256 * 1024 * 1024)
SWITCHES = {
    "delivery": "HOOK_ALERTS_ENABLED",
}
def paused(kind):
    switch = SWITCHES.get(kind)
    return bool(switch) and not env_flag(switch, True)
"""
    assert extract("config.py", text) == [
        ("env", "HOOK_MAX_RECORDS", "50000", 4),
        ("env", "HOOK_MAX_BYTES", "268435456", 5),
        ("env", "HOOK_ALERTS_ENABLED", "on", 7),
    ]


def test_no_literal_content_or_executed_expressions():
    text = """import os
os.getenv("ENDPOINT", "private.example.org")
os.getenv("ACCESS_TOKEN", "12345")
os.getenv("RETRIES", "30")
os.getenv("UNKNOWN", compute())
unrelated.get("OTHER", True)
"""
    assert extract("config.py", text) == [
        ("env", "ENDPOINT", "custom", 2),
        ("env", "ACCESS_TOKEN", "custom", 3),
        ("env", "RETRIES", "30", 4),
        ("env", "UNKNOWN", "unknown", 5),
    ]
    assert extract("bad.py", "def broken(:") == []


def test_strict_parse_distinguishes_failure_from_empty_file():
    assert extract("empty.py", "", strict=True) == []
    with pytest.raises(ValueError):
        extract("bad.py", "def broken(:", strict=True)


def test_redacted_default_equality_across_revisions():
    ids = {}

    def opaque(value):
        return ids.setdefault(value, f"custom-{len(ids)}")

    first = """os.getenv("URL", 'example.org')
os.getenv("TOKEN", 123)
"""
    renamed = first.replace("'example.org'", '"example.org"')
    changed = first.replace("example.org", "example.com").replace("123", "321")
    assert extract("a.py", first) == extract("a.py", changed)
    assert extract("a.py", first, opaque=opaque) == extract("a.py", renamed, opaque=opaque)
    assert extract("a.py", changed, opaque=opaque) == [
        ("env", "URL", "custom-2", 1), ("env", "TOKEN", "custom-3", 2),
    ]
