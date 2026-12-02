"""Rules that hold for every language: one call is one site, ORM calls in test code follow one setting,
and ORM coverage has one shape."""

from pathlib import Path


from codecop.discover import discover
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


