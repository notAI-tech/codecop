from pathlib import Path

from codecop.discover import discover


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path)


def sites(inv: dict, **where) -> list[dict]:
    return [c for c in inv["call_sites"] if all(c[k] == v for k, v in where.items())]


def test_helper_function_return_value(tmp_path):
    inv = run(tmp_path, {"h.py": '''
def _bounds_query():
    return "SELECT min(ts), max(ts) FROM source_events"

def bounds(ch_client):
    return ch_client.query(_bounds_query())
'''})
    (s,) = sites(inv, symbol="bounds")
    assert s["tables"] == ["source_events"] and s["resolution"] == "template"


