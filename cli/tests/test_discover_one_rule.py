"""Rules that hold for every language: one call is one site, ORM calls in test code follow one setting,
and ORM coverage has one shape."""

from pathlib import Path

import pytest

from codecop.discover import discover, orm_stats
from codecop.discover.base import RawSite


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path, **kw)


def site(language: str, library: str | None, sql: str | None, resolution: str, *, file: str = "src/a", line: int = 10,
         end_line: int = 10, is_test: bool = False, was_string: bool = False) -> RawSite:
    orm = None
    if library:
        orm = {"library": library, "model_or_table": "users", "operation": "select", "confidence": "high"}
        if was_string:
            orm["id_from"] = ["select u from User u", "jpql"]
    return RawSite(file=file, line=line, end_line=end_line, language=language, kind="call", sink="x.run", symbol="f",
                   sql=sql, resolution=resolution, expr="stmt", is_test=is_test, orm=orm)


# every pair of a raw-string extractor and a translator that can see the same call
PAIRS = [("python", "sqlalchemy"), ("python", "django"), ("go", "xorm"), ("go", "gorm"), ("go", "squirrel"), ("go", "sqlbuilder"),
         ("java", "jpa"), ("java", "spring-data"), ("java", "jooq"), ("java", "jdbi"), ("rust", "diesel"),
         ("typescript", "prisma"), ("typescript", "kysely"), ("typescript", "drizzle"), ("typescript", "typeorm")]


@pytest.mark.parametrize("language,library", PAIRS)
def test_the_translators_site_wins_over_an_unresolved_raw_site_of_the_same_call(language, library):
    made = site(language, library, "SELECT id FROM users", "orm")
    raw = site(language, None, None, "unresolved")
    other = site(language, None, None, "unresolved", line=11)        # another call: untouched
    kept, counts = orm_stats.one_site_per_call([raw, made, other])
    assert kept == [made, other] and counts["raw_sites_replaced"] == 1 and counts["orm_sites_dropped"] == 0


@pytest.mark.parametrize("language,library", PAIRS)
def test_the_raw_site_wins_when_its_string_is_literal_sql(language, library):
    made = site(language, library, "SELECT * FROM users", "orm")
    raw = site(language, None, "SELECT id FROM users WHERE id = $1", "literal")
    kept, counts = orm_stats.one_site_per_call([made, raw])
    assert kept == [raw] and counts["orm_sites_dropped"] == 1 and counts["raw_sites_replaced"] == 0
    # a translator's site on the same line that ends elsewhere is another call (a chain that continues): both stay
    longer = site(language, library, "SELECT * FROM users", "orm", end_line=14)
    kept, _ = orm_stats.one_site_per_call([longer, raw])
    assert kept == [longer, raw]
    # a statement that was a string before it was translated (JPQL) is the raw site itself: nothing to drop
    jpql = site(language, library, "SELECT u.id FROM users u", "orm", was_string=True)
    assert orm_stats.one_site_per_call([jpql])[0] == [jpql]


@pytest.mark.parametrize("language,library", PAIRS)
def test_orm_sites_in_test_code_follow_the_one_setting(language, library, monkeypatch):
    app = site(language, library, "SELECT id FROM users", "orm")
    test = site(language, library, "SELECT id FROM users", "orm", file="tests/a", is_test=True)
    string = site(language, library, "SELECT u.id FROM users u", "orm", file="tests/b", is_test=True, was_string=True)
    raw = site(language, None, "SELECT 1 FROM users", "literal", file="tests/c", is_test=True)
    monkeypatch.setattr(orm_stats, "IN_TESTS", False)
    kept, counts = orm_stats.one_site_per_call([app, test, string, raw])
    assert kept == [app, string, raw] and counts["test_sites_skipped"] == {library: 1}
    monkeypatch.setattr(orm_stats, "IN_TESTS", True)
    kept, counts = orm_stats.one_site_per_call([app, test, string, raw])
    assert len(kept) == 4 and counts["test_sites_skipped"] == {}


def test_the_setting_has_one_name_and_the_old_python_name_still_works():
    for settings, want in (({}, False), ({"orm_in_tests": True}, True), ({"orm_tests": True}, True),
                           ({"orm_in_tests": False, "orm_tests": True}, False)):
        orm_stats.apply_settings(settings)
        assert orm_stats.IN_TESTS is want
    orm_stats.apply_settings({})


SA_MODELS = ("from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\nclass Base(DeclarativeBase):\n    pass\n\n"
             "class User(Base):\n    __tablename__ = 'users'\n    id: Mapped[int] = mapped_column(primary_key=True)\n"
             "    name: Mapped[str] = mapped_column()\n")
SA_REPO = ("from sqlalchemy import select, text\nfrom .models import User\n\n\ndef get(session, uid):\n"
           "    return session.execute(select(User).where(User.id == uid)).scalar()\n\n\n"
           "def named(session, name):\n    stmt = select(User).where(User.name == name)\n    return session.execute(stmt).all()\n\n\n"
           "def raw(session):\n    return session.execute(text(\"SELECT id FROM users WHERE name LIKE 'a%'\"))\n")


def test_sqlalchemy_execute_of_a_select_is_one_site(tmp_path):
    inv = run(tmp_path, {"app/models.py": SA_MODELS, "app/repo.py": SA_REPO, "requirements.txt": "sqlalchemy\npsycopg2\n"})
    by_line: dict[int, list] = {}
    for c in inv["call_sites"]:
        if c["file"] == "app/repo.py":
            by_line.setdefault(c["line"], []).append(c)
    assert all(len(v) == 1 for v in by_line.values()), {k: [(c["resolution"], c["sql"]) for c in v] for k, v in by_line.items()}
    kinds = sorted(c[0]["resolution"] for c in by_line.values())
    assert kinds == ["literal", "orm", "orm"]            # the text() statement stays the string extractor's
    assert not [c for c in inv["call_sites"] if c["sql"] is None]
    assert inv["summary"]["orm"]["totals"]["raw_sites_replaced"] == 1
    # execute(text("...")) is the execute call, once
    (lit,) = [c for c in inv["call_sites"] if c["resolution"] == "literal"]
    assert lit["sink"] == "session.execute" and inv["summary"]["orm"]["totals"]["nested_calls_merged"] == 1


DJ_MODELS = "from django.db import models\n\n\nclass Product(models.Model):\n    name = models.CharField(max_length=50)\n\n    class Meta:\n        app_label = 'shop'\n"
DJ_VIEWS = "from .models import Product\n\n\ndef names():\n    return list(Product.objects.filter(name='a'))\n"
DJ_TESTS = "from shop.models import Product\n\n\ndef test_names():\n    assert Product.objects.count() == 0\n"
PRISMA = {"package.json": '{"dependencies": {"@prisma/client": "5.0.0"}}',
          "prisma/schema.prisma": 'datasource db {\n  provider = "postgresql"\n}\n\nmodel User {\n  id Int @id\n  name String\n}\n',
          "src/users.ts": "import { prisma } from './db';\nexport const all = () => prisma.user.findMany({ where: { name: 'a' } });\n",
          "src/users.test.ts": "import { prisma } from './db';\ntest('x', async () => { await prisma.user.deleteMany({}); });\n"}


@pytest.mark.parametrize("files,library", [
    ({"shop/models.py": DJ_MODELS, "shop/views.py": DJ_VIEWS, "shop/tests/test_views.py": DJ_TESTS}, "django"),
    (PRISMA, "prisma"),
])
def test_one_setting_turns_orm_translation_of_test_files_on_end_to_end(tmp_path, files, library):
    off = run(tmp_path / "off", files)
    on = run(tmp_path / "on", files, settings={"orm_in_tests": True})
    made = lambda inv: [c for c in inv["call_sites"] if c.get("orm")]
    assert made(off) and not [c for c in made(off) if c["is_test"]]
    assert [c for c in made(on) if c["is_test"]]
    assert off["summary"]["orm"]["in_tests"] is False and on["summary"]["orm"]["in_tests"] is True
    row = off["summary"]["orm"]["libraries"][library]["in_tests"]
    assert row["translated"] == 0 and (row["skipped"] or row.get("files_skipped"))


def test_orm_coverage_has_one_shape_in_every_language(tmp_path):
    go = ('package store\n\nimport "xorm.io/xorm"\n\ntype Issue struct {\n\tID int64 `xorm:"pk autoincr"`\n\tTitle string\n}\n\n'
          'func Get(e *xorm.Engine, id int64) (*Issue, error) {\n\ti := new(Issue)\n\t_, err := e.ID(id).Get(i)\n\treturn i, err\n}\n')
    rust = ('use diesel::prelude::*;\n\ndiesel::table! {\n    users (id) {\n        id -> Int4,\n        name -> Text,\n    }\n}\n\n'
            'pub fn names(conn: &mut PgConnection) -> QueryResult<Vec<String>> {\n    users::table.select(users::name).load(conn)\n}\n')
    java = ('package app;\n\nimport org.jooq.DSLContext;\n\npublic class Repo {\n    private DSLContext dsl;\n\n'
            '    public Object all() {\n        return dsl.select().from("users").where("id = 1").fetch();\n    }\n}\n')
    inv = run(tmp_path, {"go.mod": "module x\n\nrequire xorm.io/xorm v1.3.2\n", "store/issue.go": go,
                         "Cargo.toml": '[dependencies]\ndiesel = { version = "2", features = ["postgres"] }\n', "src/users.rs": rust,
                         "src/main/java/app/Repo.java": java, "app/models.py": SA_MODELS, "app/repo.py": SA_REPO, **PRISMA})
    orm = inv["summary"]["orm"]
    need = {"language", "calls_seen", "translated", "sites", "not_translated", "reasons", "in_tests", "raw_passthrough", "reasons_total"}
    assert {r["language"] for r in orm["libraries"].values()} == {"go", "rust", "java", "python", "typescript"}
    for name, row in orm["libraries"].items():
        assert need <= set(row), name
        assert all(isinstance(row[k], int) for k in ("calls_seen", "translated", "sites", "not_translated", "raw_passthrough")), name
        assert {"seen", "translated", "skipped"} <= set(row["in_tests"]), name
        assert all(set(r) == {"reason", "count", "example"} for r in row["reasons"]), name
    assert orm["totals"]["libraries"] == len(orm["libraries"]) and orm["totals"]["sites"] == sum(r["sites"] for r in orm["libraries"].values())
    # the flat map old readers use, and none of the old variants
    assert inv["summary"]["orm_calls"] == {name: row["calls_seen"] for name, row in orm["libraries"].items()}
    assert all(isinstance(v, int) for v in inv["summary"]["orm_calls"].values())
    assert not {"orm_coverage", "orm_go", "orm_calls_in_tests"} & set(inv["summary"])


def test_a_site_that_replaces_a_raw_site_carries_the_id_the_raw_site_had(tmp_path):
    files = {"app/models.py": SA_MODELS, "app/repo.py": SA_REPO, "requirements.txt": "sqlalchemy\npsycopg2\n"}
    before = run(tmp_path / "a", files, settings={"orm": False})        # what the raw-string extractor alone reports
    after = run(tmp_path / "b", files)
    (old,) = [c for c in before["call_sites"] if c["sql"] is None]
    (new,) = [c for c in after["call_sites"] if c["line"] == old["line"] and c["file"] == old["file"]]
    assert new["resolution"] == "orm" and new["id"] != old["id"] and old["id"] in new["previous_ids"]
    # the inner text(...) call that execute() now stands for: its id is kept the same way, and nothing was renumbered
    (lit,) = [c for c in after["call_sites"] if c["resolution"] == "literal"]
    assert lit["previous_ids"][0] == lit["id"] + "-2" and len(lit["previous_ids"]) == 2      # the id and the stable id it had
    assert all("previous_ids" not in c for c in after["call_sites"] if c is not new and c is not lit)
    # two scans of the same tree give the same ids
    again = run(tmp_path / "c", files)
    assert [(c["id"], c.get("previous_ids")) for c in again["call_sites"]] == [(c["id"], c.get("previous_ids")) for c in after["call_sites"]]
