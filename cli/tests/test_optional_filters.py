"""Conditional filters built by ORM code: kept as optional filters in the site's text (SQLAlchemy condition lists, a
class's own refine helper, a Prisma `where` chosen by a ternary), and the measured form chosen from them (baseline)."""

from pathlib import Path

from codecop import baseline
from test_discover_orm_python import orm, sa


def test_sqlalchemy_condition_list_and_refine_helper(tmp_path: Path):
    inv = sa(tmp_path, '''
from sqlalchemy import and_, func, select

from .models import User


class Repo:
    def __init__(self, session):
        self._session = session

    async def listing(self, team_id: int, q: str | None = None, active: bool | None = None):
        conds = [User.team_id == team_id]
        if active is not None:
            conds.append(User.active == active)
        if q:
            conds.append(User.email.ilike(f"%{q}%"))
        return (await self._session.execute(select(User.id).where(*conds))).all()

    async def counted(self, team_id: int, q: str | None = None):
        base = select(User.id).where(User.team_id == team_id)
        base = self._filters(base, q=q)
        return (await self._session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()

    @staticmethod
    def _filters(stmt, *, q=None, tags=None):
        if q:
            stmt = stmt.where(User.email.ilike(f"%{q}%"))
        if tags:
            stmt = stmt.where(User.email.overlap(tags))
        return stmt
''')
    by = {c["symbol"].split(".")[-1]: c["sql"] for c in orm(inv)}
    assert by["listing"] == ("SELECT users.id FROM users WHERE users.team_id = «team_id» AND «optional: users.active = active» "
                             "AND «optional: LOWER(users.email_address) LIKE LOWER(f'%(q)%')»")
    assert "«optional: LOWER(users.email_address) LIKE LOWER(" in by["counted"]
    assert "«optional: users.email_address && tags»" in by["counted"]
    assert "what _filters adds" not in by["counted"]


def _site(sql: str) -> dict:
    return {"sql": sql, "resolution": "orm"}


TYPES = {"events": {"project_id": "uuid", "started_at": "timestamptz", "user_id": "varchar", "name": "text", "tags": "text[]"}}


def test_optional_value_written_as_a_call_or_subscript_is_one_parameter():
    got = baseline.orm_parts(_site("SELECT COUNT(*) FROM events WHERE events.project_id = «p» AND "
                                   "«optional: events.started_at >= parse_when(opts['since'])» AND "
                                   "«optional: events.user_id = opts['owner']»"), ["events"], TYPES)
    sql = got["sql"]
    assert "t(filters" not in sql and "['owner']" not in sql
    assert "events.started_at >= $" in sql and "events.user_id = $" in sql


