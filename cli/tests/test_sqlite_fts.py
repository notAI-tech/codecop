"""Validate SQLite FTS5 declarations and exercise MATCH with generated documents."""
import pytest

from codecop import baseline, datagen, definitions
from codecop.engines.sqlite import SqliteSandbox

SEARCH = {"name": "articles", "create_sql": """
    CREATE VIRTUAL TABLE IF NOT EXISTS articles USING fts5(
        ref UNINDEXED, "subject", body, prefix='2 3', tokenize="porter unicode61"
    );
    INSERT INTO articles(articles, rank) VALUES ('rank', 'bm25(1, 5, 2)');
"""}


def test_fts5_visible_columns_and_pseudo_columns_are_separate():
    assert definitions.fts5_columns(SEARCH) == {"subject": True, "body": True, "ref": False}
    candidates = [{"baseline_sql": f"SELECT {c} FROM articles WHERE articles MATCH {{q:TEXT}}"}
                  for c in ["rowid, ref, rank", "prefix", "tokenize", "invented"]]
    rank, _ = definitions.complete({"engine": "sqlite", "candidates": candidates, "table_definitions": [SEARCH]}, {})
    assert ["held_back" in c for c in rank["candidates"]] == [False, True, True, True]


@pytest.mark.parametrize("module", ["fts4(title)", "fts5(title, content='')", "fts5(title, content='docs')"])
def test_nonstandard_document_sources_require_separate_handling(module):
    sql = "CREATE VIRTUAL TABLE articles USING " + module
    assert definitions.fts5_columns({"name": "articles", "create_sql": sql}) == {}


def test_generated_fts5_documents_can_match_both_search_and_filter():
    query = {"finding": "Q-001", "tables": ["articles"], "reconstruction": {"representative": True},
             "params": {"q": "travel", "ref": "article_a"},
             "baseline_sql": "SELECT rank FROM articles WHERE articles MATCH {q:TEXT} AND ref={ref:TEXT}"}
    rank = {"engine": "sqlite", "candidates": [query], "table_definitions": [SEARCH]}
    _, prof, _ = baseline.extend(rank, None, {"call_sites": []}, "sqlite")
    table = prof["tables"][0]
    assert [c["name"] for c in table["columns"]] == ["ref", "subject", "body"]
    with SqliteSandbox() as db:
        if not db.rows("SELECT sqlite_compileoption_used('ENABLE_FTS5') AS ok")[0]["ok"]:
            pytest.skip("SQLite library lacks FTS5")
        db.create_table({**SEARCH, "create_sql": SEARCH["create_sql"] + "INSERT INTO articles(body) VALUES ('skip me')"})
        assert db.rows("SELECT count(*) AS n FROM articles") == [{"n": 0}]
        assert db.rows("SELECT v FROM articles_config WHERE k='rank'") == [{"v": "bm25(1, 5, 2)"}]
        db.load("articles", db.insert_statements("articles", 1000, table["columns"], db.column_types("articles"),
                                                  fixtures=table["fixtures"], placed=datagen.place_fixtures([table])))
        assert db.rows(query["baseline_sql"], query["params"])
