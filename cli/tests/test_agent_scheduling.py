import threading
from types import SimpleNamespace

from codecop import census, likely, verdicts


def test_census_packs_partial_files_without_dropping_or_reordering_parts():
    pieces = [(str(i), 1, 1, "x" * n) for i, n in enumerate((6, 7, 4, 3))]
    batches = census._chunks(pieces, 10)
    assert batches == [[pieces[0], pieces[2]], [pieces[1], pieces[3]]]
    assert census._chunks(pieces[:2], 10) == [[pieces[0]], [pieces[1]]]
    assert census._chunks([], 10) == []


def test_independent_reviewers_overlap_and_prioritize_change(tmp_path):
    barrier = threading.Barrier(2, timeout=5)
    seen = []
    class Runner:
        def run(self, prompt, schema, root, *, model, timeout_s):
            key = "H1" if "### id H1 " in prompt else "H2"
            seen.append((key, model))
            barrier.wait()
            return SimpleNamespace(output={"reviews": [{"id": key}]}, cost_usd=0.01)

    first = [{"id": "H1", "title": "A"}]
    later = [{"id": "H2", "title": "B"}]
    settings = likely.settings_of(None)
    groups = [(role, first, later) for role in likely.ROLES]
    stats = likely._ask_roles(groups, tmp_path, Runner(), verdicts.Store(tmp_path), settings, 2, None)
    assert stats["asked"] == stats["calls"] == 4
    assert stats["cost_usd"] == 0.04
    assert [key for key, model in seen] == ["H1", "H1", "H2", "H2"]
    for lead in first + later:
        for role in likely.ROLES:
            record = verdicts.Store(tmp_path).get(likely.key_of(tmp_path, role, lead))
            assert record["model"] == settings["model" if role == "confirm" else "adversarial_model"]


def test_sqlite_profile_preserves_ranked_dependencies_and_can_expand(tmp_path, monkeypatch):
    from codecop import cli
    monkeypatch.delenv("CODECOP_CONFIG", raising=False)
    rank = {"engine": "sqlite", "table_definitions": [{"name": "accounts"}, {"name": "relationships"}],
            "candidates": [{"finding": "Q1", "tables": ["accounts"]}]}
    extra = {"table_definitions": [{"name": "logs"}],
             "candidates": [{"finding": "B1", "tables": ["logs"]}]}
    monkeypatch.setattr(cli, "_with_baseline", lambda *args, **kwargs: (extra, {}, {}))
    assert cli._profile_rank(tmp_path, tmp_path, rank) == rank
    assert len(cli._profile_rank(tmp_path, tmp_path, dict(rank, engine="postgres"))["table_definitions"]) == 3
    (tmp_path / "codecop.toml").write_text("[profile]\ninclude_baseline = true\n")
    expanded = cli._profile_rank(tmp_path, tmp_path, rank)
    assert [t["name"] for t in expanded["table_definitions"]] == ["accounts", "relationships", "logs"]
    assert [c["finding"] for c in expanded["candidates"]] == ["Q1", "B1"]
