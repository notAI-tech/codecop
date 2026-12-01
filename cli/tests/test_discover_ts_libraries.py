"""TypeScript ORM and builder libraries: Sequelize and Knex calls become SQL sites; Drizzle tables imported under an alias."""

from __future__ import annotations

import json
from pathlib import Path

from codecop.discover import discover


def _repo(tmp_path: Path, deps: dict, files: dict[str, str]) -> Path:
    (tmp_path / "package.json").write_text(json.dumps({"name": "app", "dependencies": deps}))
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return tmp_path


def _orm(inv: dict, lib: str) -> list[dict]:
    return [s for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == lib]


SEQ_MODELS = """
import { Table, Column, Model, PrimaryKey, DeletedAt, BelongsTo, ForeignKey, DataType } from "sequelize-typescript";

class Base extends Model {
  @PrimaryKey
  @Column(DataType.UUID)
  id: string;

  @DeletedAt
  deletedAt: Date | null;
}

@Table({ tableName: "teams", modelName: "team" })
export class Team extends Base {
  @Column
  name: string;
}

@Table({ tableName: "pins", modelName: "pin" })
export class Pin extends Base {
  @Column
  index: string;

  @ForeignKey(() => Team)
  @Column(DataType.UUID)
  teamId: string;

  @BelongsTo(() => Team, "teamId")
  team: Team;
}
"""

SEQ_USE = """
import { Op } from "sequelize";
import { Pin, Team } from "./models";

export async function list(teamId: string, ids: string[]) {
  const pins = await Pin.findAll({
    where: { teamId, id: { [Op.in]: ids }, index: { [Op.ne]: null } },
    include: [{ model: Team, as: "team", required: true }],
    order: [["createdAt", "DESC"]],
    limit: 25,
  });
  const n = await Pin.count({ where: { teamId } });
  await Pin.destroy({ where: { teamId } });
  const pin = await Pin.findByPk(ids[0]);
  pin.index = "a";
  await pin.save();
  return [pins, n];
}
"""


def test_sequelize_calls_and_tables(tmp_path):
    root = _repo(tmp_path, {"sequelize": "^6", "sequelize-typescript": "^2", "pg": "^8"},
                 {"src/models.ts": SEQ_MODELS, "src/use.ts": SEQ_USE})
    inv = discover(root)
    sites = {s["orm"]["operation"]: s for s in _orm(inv, "sequelize")}
    find = sites["findAll"]["sql"]
    assert 'FROM "pins" INNER JOIN "teams" AS "team" ON "team"."id" = "pins"."teamId"' in find
    assert '"pins"."teamId" = «teamId»' in find and '"pins"."id" IN («ids»)' in find
    assert '"pins"."index" IS NOT NULL' in find and '"pins"."deletedAt" IS NULL' in find
    assert find.endswith('ORDER BY "pins"."createdAt" DESC LIMIT 25')
    assert sites["count"]["sql"] == 'SELECT count(*) AS "count" FROM "pins" WHERE "teamId" = «teamId» AND "deletedAt" IS NULL'
    # paranoid: destroy is a soft delete
    assert sites["destroy"]["sql"].startswith('UPDATE "pins" SET "deletedAt" = «now» WHERE "teamId" = «teamId»')
    assert 'UPDATE "pins" SET "index" = «value of index»' in sites["save"]["sql"]
    assert all(s["orm"]["mechanism"] == "orm_api" for s in sites.values())
    tables = {t["name"]: t for t in inv["tables"]}
    assert {"pins", "teams"} <= set(tables)
    assert {"id", "index", "teamId", "deletedAt"} <= {c["name"] for c in tables["pins"]["columns"]}


KNEX_USE = """
import knex from "knex";
const db = knex({ client: "pg" });

export async function users(email: string, roles: string[], admin: boolean) {
  const q = db("users").select("id", "email").where({ email }).whereIn("role", roles);
  if (admin) q.andWhere("admin", true);
  const rows = await q.orderBy("created_at", "desc").limit(10);
  await db("users").where("id", 5).update({ email });
  await db.insert({ email, role: "x" }).into("users").returning("id");
  return rows;
}

export async function up(knex) {
  await knex.schema.createTable("users", (table) => {
    table.increments("id");
    table.string("email").notNullable().unique();
    table.string("role");
  });
}
"""


def test_knex_chains_and_schema(tmp_path):
    root = _repo(tmp_path, {"knex": "^3", "pg": "^8"}, {"src/users.ts": KNEX_USE})
    inv = discover(root)
    sql = [s["sql"] for s in _orm(inv, "knex")]
    assert any(s.startswith('SELECT "id", "email" FROM "users" WHERE "email" = «email» AND "role" IN («roles») AND «optional:')
               and s.endswith('ORDER BY "created_at" DESC LIMIT 10') for s in sql), sql
    assert 'UPDATE "users" SET "email" = «email» WHERE "id" = 5' in sql
    assert 'INSERT INTO "users" ("email", "role") VALUES («email», \'x\') RETURNING "id"' in sql
    assert any(s.startswith('CREATE TABLE "users" ("id" serial NOT NULL, "email" varchar(255) NOT NULL') for s in sql)
    users = next(t for t in inv["tables"] if t["name"] == "users")
    assert [c["name"] for c in users["columns"]] == ["id", "email", "role"]


DRIZZLE_SCHEMA = """
import { pgTable, text, uuid } from "drizzle-orm/pg-core";
export const sites = pgTable("sites", { id: uuid("id"), hostname: text("hostname") });
"""
DRIZZLE_USE = """
import { eq } from "drizzle-orm";
import { sites as sitesTable } from "./schema";
declare const WIKI: any;
export async function host(id: string) {
  return WIKI.db.select().from(sitesTable).where(eq(sitesTable.id, id));
}
"""


def test_drizzle_table_imported_under_an_alias(tmp_path):
    root = _repo(tmp_path, {"drizzle-orm": "^0.30"}, {"src/schema.ts": DRIZZLE_SCHEMA, "src/use.ts": DRIZZLE_USE})
    inv = discover(root)
    sql = [s["sql"] for s in _orm(inv, "drizzle")]
    assert any('FROM "sites" WHERE "sites"."id" = «id»' in s for s in sql), sql
