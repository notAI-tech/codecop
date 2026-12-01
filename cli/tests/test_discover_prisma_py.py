"""Prisma Client Python reads (litellm's `prisma_client.db.<model>.find_many(...)`) as SQL sites."""

from pathlib import Path

from codecop.discover import discover

SCHEMA = '''datasource client {
  provider = "postgresql"
  url      = env("DATABASE_URL")
}

generator client_py {
  provider = "prisma-client-py"
}

model LiteLLM_TeamTable {
  team_id    String   @id @default(uuid())
  team_alias String?
  org_id     String?
  created_at DateTime @default(now()) @map("created_at")
  keys       LiteLLM_VerificationToken[]
}

model LiteLLM_VerificationToken {
  token      String   @id
  key_name   String?
  user_id    String?
  team_id    String?
  spend      Float    @default(0.0)
  expires    DateTime?
  team       LiteLLM_TeamTable? @relation(fields: [team_id], references: [team_id])
}
'''
APP = '''from typing import Optional


class Proxy:
    def __init__(self, prisma_client):
        self.prisma_client = prisma_client

    async def get_key(self, hashed: str):
        return await self.prisma_client.db.litellm_verificationtoken.find_unique(where={"token": hashed}, include={"team": True})

    async def keys_of(self, user_id: str, teams: list, limit: int):
        return await self.prisma_client.db.litellm_verificationtoken.find_many(
            where={"user_id": user_id, "team_id": {"in": teams}, "expires": None, "OR": [{"spend": {"gt": 10}}, {"key_name": {"contains": "x", "mode": "insensitive"}}]},
            order={"spend": "desc"},
            take=limit,
        )

    async def count_team(self, team_id: str):
        for t in [team_id]:
            await self.prisma_client.db.litellm_verificationtoken.count(where={"team_id": t})

    async def teams(self, where: dict):
        return await self.prisma_client.db.litellm_teamtable.find_many(where=where, include={"keys": True})

    async def rename(self, team_id: str):
        await self.prisma_client.db.litellm_teamtable.update(where={"team_id": team_id}, data={"team_alias": "x"})
'''


def test_python_prisma_reads_are_translated(tmp_path: Path):
    (tmp_path / "schema.prisma").write_text(SCHEMA)
    (tmp_path / "proxy").mkdir()
    (tmp_path / "proxy" / "keys.py").write_text(APP)
    (tmp_path / "requirements.txt").write_text("prisma==0.11.0\n")
    inv = discover(tmp_path)
    got = [s for s in inv["call_sites"] if s.get("resolution") == "orm"]
    by: dict[str, list[str]] = {}
    for s in got:
        by.setdefault(s["symbol"].split(".")[-1], []).append(s["sql"])
    cols = '"token", "key_name", "user_id", "team_id", "spend", "expires"'
    assert by["get_key"] == [f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "token" = $1 LIMIT 1',
                             'SELECT "team_id", "team_alias", "org_id", "created_at" FROM "LiteLLM_TeamTable" WHERE "team_id" IN («team_id of the LiteLLM_VerificationToken rows»)'], by
    assert by["keys_of"] == [f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "user_id" = $1 AND "team_id" IN («teams») AND "expires" IS NULL '
                             'AND ("spend" > $2 OR "key_name" ILIKE $3) ORDER BY "spend" DESC LIMIT «limit»'], by
    assert by["count_team"] == ['SELECT COUNT(*) FROM "LiteLLM_VerificationToken" WHERE "team_id" = $1']
    assert next(s for s in got if s["symbol"].endswith("count_team"))["in_loop"] is True
    teams = by["teams"]
    assert teams[0].startswith('SELECT "team_id"') and "WHERE «where»" in teams[0]
    assert teams[1] == f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "team_id" IN («keys of the LiteLLM_TeamTable rows»)'
    assert "rename" not in by
    assert all(s["engine"] == "postgres" for s in got)
    summary = inv["summary"]["orm"]["libraries"]["prisma_py"]
    assert summary["translated"] == 4 and summary["calls_seen"] == 5, summary
