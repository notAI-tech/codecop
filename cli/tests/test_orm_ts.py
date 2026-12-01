"""TypeScript ORM and builder calls as SQL sites: Prisma, Kysely, Drizzle, TypeORM; Sequelize counted only.
Every fixture is synthetic."""

from pathlib import Path

from codecop.discover import discover

BT = "`"

PRISMA_SCHEMA = '''
datasource db {
  provider = "postgresql"
  url      = env("DATABASE_URL")
}

model User {
  id        String   @id
  email     String   @unique
  name      String?
  orgId     String   @map("org_id")
  createdAt DateTime @default(now()) @map("created_at")
  posts     Post[]
  teams     Team[]
  @@map("users")
}

model Post {
  id       String  @id
  authorId String  @map("author_id")
  title    String
  status   String
  views    Int     @default(0)
  author   User    @relation(fields: [authorId], references: [id])
  comments Comment[]
  @@unique([authorId, title])
  @@map("posts")
}

model Comment {
  id     String @id
  postId String @map("post_id")
  body   String
  post   Post   @relation(fields: [postId], references: [id])
}

model Team {
  id      String @id
  name    String
  members User[]
}
'''


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path, **kw)


def orm(inv: dict, library: str | None = None) -> list[dict]:
    return [c for c in inv["call_sites"] if c.get("orm") and (library is None or c["orm"]["library"] == library)]


def lib(inv, name):
    """One library's row of the ORM coverage structure (summary.orm.libraries)."""
    return inv["summary"]["orm"]["libraries"][name]


def why(inv, name):
    return {r["reason"]: r["count"] for r in lib(inv, name)["reasons"]}


def sql_of(inv: dict, symbol: str) -> list[str]:
    return [c["sql"] for c in orm(inv) if c["symbol"] == symbol]


def one(inv: dict, symbol: str) -> dict:
    hits = [c for c in orm(inv) if c["symbol"] == symbol]
    assert len(hits) == 1, [(c["line"], c["sql"]) for c in hits]
    return hits[0]


def prisma(tmp_path: Path, body: str, schema: str = PRISMA_SCHEMA) -> dict:
    return run(tmp_path, {
        "package.json": '{"dependencies": {"@prisma/client": "5.0.0"}}',
        "prisma/schema.prisma": schema,
        "src/repo.ts": 'import { PrismaClient } from "@prisma/client";\nconst prisma = new PrismaClient();\n' + body,
    })


# ---------------------------------------------------------------------------------------------------- Prisma

def test_prisma_where_operators_order_take_and_mapped_names(tmp_path):
    inv = prisma(tmp_path, '''
export async function list(orgId: string, ids: string[], page: number) {
  return prisma.user.findMany({
    where: { orgId, id: { in: ids }, name: { contains: "bob", mode: "insensitive" }, email: { not: null },
             createdAt: { gte: since, lt: until }, OR: [{ name: null }, { name: { startsWith: "a" } }] },
    orderBy: [{ createdAt: "desc" }, { id: "asc" }],
    take: 20,
    skip: page * 20,
    select: { id: true, email: true },
  });
}
export async function purge(traceIds: string[], projectId: string) {
  await prisma.post.deleteMany({ where: { authorId: { in: traceIds }, status: projectId } });
}
''')
    s = one(inv, "list")
    assert s["sql"] == (
        'SELECT "id", "email" FROM "users" WHERE "org_id" = «orgId» AND "id" IN («ids») AND "name" ILIKE \'%\' || \'bob\' || \'%\' '
        'AND "email" IS NOT NULL AND "created_at" >= «since» AND "created_at" < «until» '
        'AND (("name" IS NULL) OR ("name" LIKE \'a\' || \'%\')) ORDER BY "created_at" DESC, "id" LIMIT 20 OFFSET «page * 20»')
    assert s["resolution"] == "orm" and s["parse_ok"] and s["engine"] == "postgres" and s["tables"] == ["users"]
    assert s["orm"] == {"library": "prisma", "model_or_table": "users", "operation": "findMany", "confidence": "high"}
    assert s["sink"] == "prisma.user.findMany" and s["kind"] == "call" and "offset_paging" in s["flags"]
    d = one(inv, "purge")
    assert d["sql"] == 'DELETE FROM "posts" WHERE "author_id" IN («traceIds») AND "status" = «projectId»'
    assert d["statement"] == "delete" and d["tables"] == ["posts"]
    assert lib(inv, "prisma")["calls_seen"] == 2
    assert lib(inv, "prisma")["translated"] == 2
    # the original summary count stays
    assert inv["summary"]["orm_calls"] == {"prisma": 2}


def test_prisma_where_variable_with_conditional_assignment_and_spread(tmp_path):
    inv = prisma(tmp_path, '''
export async function page(orgId: string, status?: string, extra?: object) {
  const where: any = { orgId };
  if (status) {
    where.name = status;
  }
  const [items, total] = await Promise.all([
    prisma.user.findMany({ where, orderBy: { createdAt: "desc" }, take: 10 }),
    prisma.user.count({ where }),
  ]);
  return prisma.user.findFirst({ where: { ...extra, ...(status ? { name: status } : {}), email: "a@b.c" } });
}
''')
    many, count, first = sql_of(inv, "page")
    assert many == ('SELECT "id", "email", "name", "org_id", "created_at" FROM "users" WHERE "org_id" = «orgId» '
                    'AND «optional: where.name = status» ORDER BY "created_at" DESC LIMIT 10')
    assert count == 'SELECT COUNT(*) FROM "users" WHERE "org_id" = «orgId» AND «optional: where.name = status»'
    assert first == ('SELECT "id", "email", "name", "org_id", "created_at" FROM "users" WHERE "email" = \'a@b.c\' '
                     'AND «...extra» AND «...status ? {name: status} : {}» LIMIT 1')
    assert all(c["parse_ok"] for c in orm(inv))
    assert "filters added under a condition: name" in orm(inv)[0]["orm"]["notes"]


def test_prisma_relation_filters_are_exists_subqueries(tmp_path):
    inv = prisma(tmp_path, '''
export const withPosts = (title: string) =>
  prisma.user.findMany({ where: { posts: { some: { title } }, teams: { none: { name: "x" } } }, select: { id: true } });
export const byAuthor = (email: string) =>
  prisma.post.count({ where: { author: { email }, comments: { every: { body: "ok" } } } });
''')
    assert one(inv, "withPosts")["sql"] == (
        'SELECT "users"."id" FROM "users" WHERE EXISTS (SELECT 1 FROM "posts" AS "j1" WHERE "j1"."author_id" = "users"."id" '
        'AND "j1"."title" = «title») AND NOT EXISTS (SELECT 1 FROM "Team" AS "j2" INNER JOIN "_TeamToUser" ON '
        '"_TeamToUser"."A" = "j2"."id" WHERE "_TeamToUser"."B" = "users"."id" AND "j2"."name" = \'x\')')
    assert one(inv, "withPosts")["tables"] == ["users", "posts", "Team", "_TeamToUser"]
    assert one(inv, "byAuthor")["sql"] == (
        'SELECT COUNT(*) FROM "posts" WHERE EXISTS (SELECT 1 FROM "users" AS "j1" WHERE "j1"."id" = "posts"."author_id" '
        'AND "j1"."email" = «email») AND NOT EXISTS (SELECT 1 FROM "Comment" AS "j2" WHERE "j2"."post_id" = "posts"."id" '
        'AND NOT ("j2"."body" = \'ok\'))')


def test_prisma_include_is_one_statement_per_relation_level(tmp_path):
    inv = prisma(tmp_path, '''
export async function load(id: string) {
  return prisma.user.findUnique({
    where: { id },
    include: { posts: { where: { status: "live" }, include: { comments: true }, orderBy: { title: "asc" } } },
  });
}
''')
    main, posts, comments = [c for c in orm(inv) if c["symbol"] == "load"]
    assert main["sql"] == 'SELECT "id", "email", "name", "org_id", "created_at" FROM "users" WHERE "id" = «id» LIMIT 1'
    assert posts["sql"] == ('SELECT "id", "author_id", "title", "status", "views" FROM "posts" WHERE "author_id" IN '
                            '(«User.id of the parent rows») AND "status" = \'live\' ORDER BY "title"')
    assert comments["sql"] == 'SELECT "id", "post_id", "body" FROM "Comment" WHERE "post_id" IN («Post.id of the parent rows»)'
    assert posts["orm"]["notes"] == "include User.posts: one IN query per relation level"
    assert comments["orm"]["notes"] == "include User.posts.comments: one IN query per relation level"
    assert {c["line"] for c in (main, posts, comments)} == {main["line"]} and len({c["id"] for c in (main, posts, comments)}) == 3
    # the one documented shape of ORM coverage, whole
    assert lib(inv, "prisma") == {
        "language": "typescript", "calls_seen": 1, "translated": 1, "sites": 3, "not_translated": 0, "reasons": [],
        "in_tests": {"seen": 0, "translated": 0, "skipped": 0}, "raw_passthrough": 0, "reasons_total": 0}
    assert inv["summary"]["orm"]["totals"]["sites"] == 3 and inv["summary"]["orm_calls"] == {"prisma": 1}


def test_prisma_relation_joins_preview_is_one_statement_with_lateral(tmp_path):
    schema = PRISMA_SCHEMA.replace('datasource db {', 'generator client {\n  provider = "prisma-client-js"\n'
                                   '  previewFeatures = ["relationJoins"]\n}\n\ndatasource db {')
    inv = prisma(tmp_path, '''
export const load = (id: string) => prisma.post.findFirst({ where: { id }, select: { id: true, author: { select: { email: true } } } });
''', schema)
    s = one(inv, "load")
    assert s["sql"] == ('SELECT "posts"."id", "posts"."author_id", "author".* FROM "posts" LEFT JOIN LATERAL (SELECT "j1"."email" '
                        'FROM "users" AS "j1" WHERE "j1"."id" = "posts"."author_id") AS "author" ON TRUE WHERE "posts"."id" = «id» LIMIT 1')
    assert "relationJoins" in s["orm"]["notes"] and s["parse_ok"] and s["tables"] == ["posts", "users"]


def test_prisma_writes_upsert_aggregate_group_by_and_transaction_client(tmp_path):
    inv = prisma(tmp_path, '''
export async function writes(u: any, rows: any[]) {
  await prisma.$transaction(async (tx) => {
    await tx.user.create({ data: { id: u.id, email: u.email, orgId: "o1" }, select: { id: true } });
    await tx.post.createMany({ data: rows.map((r) => ({ id: r.id, authorId: u.id, title: r.title, status: "new" })), skipDuplicates: true });
    await tx.post.update({ where: { authorId_title: { authorId: u.id, title: "t" } }, data: { views: { increment: 1 }, status: "seen" } });
    await tx.post.updateMany({ where: { authorId: u.id }, data: { status: "archived" } });
    await tx.user.upsert({ where: { email: u.email }, create: { id: u.id, email: u.email, orgId: "o" }, update: { name: u.name } });
    await tx.comment.delete({ where: { id: u.commentId } });
  });
}
export async function stats(orgId: string) {
  const a = await prisma.post.aggregate({ _sum: { views: true }, _count: true, where: { status: "live" } });
  return prisma.post.groupBy({ by: ["status"], _count: { _all: true }, where: { authorId: orgId }, orderBy: { status: "asc" } });
}
export class Repo {
  constructor(private readonly prismaClient: PrismaClient) {}
  byArgs(args: any) { return this.prismaClient.user.findMany(args); }
}
''')
    create, many, update, update_many, upsert, delete = sql_of(inv, "writes")
    assert create == 'INSERT INTO "users" ("id", "email", "org_id") VALUES («u.id», «u.email», \'o1\') RETURNING "id"'
    assert many == ('INSERT INTO "posts" ("id", "author_id", "title", "status") VALUES («r.id», «u.id», «r.title», \'new\') '
                    'ON CONFLICT DO NOTHING')
    assert update == ('UPDATE "posts" SET "views" = "views" + 1, "status" = \'seen\' WHERE "author_id" = «u.id» AND "title" = \'t\' '
                      'RETURNING "id", "author_id", "title", "status", "views"')
    assert update_many == 'UPDATE "posts" SET "status" = \'archived\' WHERE "author_id" = «u.id»'
    assert upsert == ('INSERT INTO "users" ("id", "email", "org_id") VALUES («u.id», «u.email», \'o\') ON CONFLICT ("email") '
                      'DO UPDATE SET "name" = «u.name» RETURNING "id", "email", "name", "org_id", "created_at"')
    assert delete == 'DELETE FROM "Comment" WHERE "id" = «u.commentId» RETURNING "id", "post_id", "body"'
    agg, grouped = sql_of(inv, "stats")
    assert agg == 'SELECT SUM("views"), COUNT(*) FROM "posts" WHERE "status" = \'live\''
    assert grouped == 'SELECT "status", COUNT(*) FROM "posts" WHERE "author_id" = «orgId» GROUP BY "status" ORDER BY "status"'
    by_args = one(inv, "Repo.byArgs")
    assert by_args["sql"] == 'SELECT "id", "email", "name", "org_id", "created_at" FROM "users" «args»'
    assert by_args["orm"]["confidence"] == "medium" and by_args["tables"] == ["users"] and by_args["parse_ok"]
    assert all(c["parse_ok"] for c in orm(inv))
    statements = {c["sql"].split()[0]: c["statement"] for c in orm(inv)}
    assert statements == {"INSERT": "insert", "UPDATE": "update", "DELETE": "delete", "SELECT": "select"}


def test_prisma_run_time_arguments_list_filters_and_read_back_under_relation_joins(tmp_path):
    schema = PRISMA_SCHEMA.replace("  teams     Team[]", "  teams     Team[]\n  tags      String[]").replace(
        "datasource db {", 'generator client {\n  provider = "prisma-client-js"\n  previewFeatures = ["relationJoins"]\n}\n\ndatasource db {')
    inv = prisma(tmp_path, '''
export const page = (take: number, last?: any) =>
  prisma.user.findMany({ take, ...(last ? { cursor: { id: last.id }, skip: 1 } : {}), orderBy: { id: "asc" }, select: { id: true } });
export const tagged = (tags: string[]) => prisma.user.deleteMany({ where: { orgId: untag(x), tags: byTags(tags) } });
export const rename = (id: string, name: string) =>
  prisma.user.update({ where: { id }, data: { name }, select: { id: true, posts: { select: { title: true } } } });
''', schema)
    # a conditional spread of the arguments is not dropped: the statement says that part is decided at run time
    page = one(inv, "page")
    assert page["sql"] == 'SELECT "id" FROM "users" WHERE «...last ? {cursor: {id: last.id}, skip: 1} : {}» ORDER BY "id" LIMIT «take»'
    assert "arguments spread in at run time" in page["orm"]["notes"] and page["parse_ok"]
    # a list field compared with something built elsewhere is a filter object, not an equality
    assert one(inv, "tagged")["sql"] == 'DELETE FROM "users" WHERE "org_id" = «untag(x)» AND «tags: byTags(tags)»'
    write, read_back = sql_of(inv, "rename")
    assert write == 'UPDATE "users" SET "name" = «name» WHERE "id" = «id» RETURNING "id"'
    assert read_back == ('SELECT "users"."id", "posts".* FROM "users" LEFT JOIN LATERAL (SELECT "j1"."title" FROM "posts" AS "j1" '
                         'WHERE "j1"."author_id" = "users"."id") AS "posts" ON TRUE WHERE "users"."id" = «the written row»')


def test_prisma_loop_flag_test_files_dynamic_model_and_not_a_client(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"dependencies": {"@prisma/client": "5.0.0"}}',
        "prisma/schema.prisma": PRISMA_SCHEMA,
        "src/n1.ts": '''
import { prisma } from "./db";
export async function resolve(deps: { name: string }[], model: string) {
  for (const dep of deps) {
    await prisma.post.findFirst({ where: { title: dep.name } });
  }
  await (prisma as any)[model].findMany({ where: {} });
  await caller.user.findMany({ limit: 1 });
  await session.user.update({ name: "x" });
}
''',
        "src/n1.test.ts": 'import { prisma } from "./db";\ntest("x", async () => { await prisma.user.deleteMany(); });\n',
    })
    app = [c for c in orm(inv) if not c["is_test"]]
    assert [c["sql"] for c in app if c["orm"]["confidence"] == "high"] == [
        'SELECT "id", "author_id", "title", "status", "views" FROM "posts" WHERE "title" = «dep.name» LIMIT 1']
    assert app[0]["in_loop"] and "in_loop" in app[0]["flags"]
    # `session.user.update` matches a model and an operation: kept, at medium confidence, with what was assumed
    guess = [c for c in app if c["orm"]["confidence"] == "medium"]
    assert len(guess) == 1 and "taken to be a Prisma client" in guess[0]["orm"]["notes"]
    stats = lib(inv, "prisma")
    assert stats["calls_seen"] == 3 and stats["translated"] == 2
    assert why(inv, "prisma") == {"model chosen at run time (client[model])": 1}
    assert stats["reasons"][0]["example"].startswith("src/")
    # the call in the test file is counted and, by default, not written out
    assert stats["in_tests"] == {"seen": 1, "translated": 0, "skipped": 1, "sites_skipped": 1}
    assert [c["sql"] for c in orm(inv) if c["is_test"]] == []


def test_prisma_site_ids_do_not_move_with_formatting(tmp_path):
    a = prisma(tmp_path / "a", 'export const f = (id: string) => prisma.user.findMany({ where: { id, orgId: { in: [1, 2] } }, take: n * 2 });\n')
    b = prisma(tmp_path / "b", '''export const f = (id: string) =>
  prisma.user.findMany({
    where: {
      id,
      orgId: {
        in: [
          1,
          2,
        ],
      },
    },
    take: n *
      2,
  });
''')
    assert [c["id"] for c in orm(a)] == [c["id"] for c in orm(b)] and [c["sql"] for c in orm(a)] == [c["sql"] for c in orm(b)]
    assert [c["stable_id"] for c in orm(a)] == [c["stable_id"] for c in orm(b)]


def test_raw_sites_keep_their_ids_and_carry_no_orm_key(tmp_path):
    files = {
        "package.json": '{"dependencies": {"@prisma/client": "5.0.0", "pg": "8.0.0"}}',
        "prisma/schema.prisma": PRISMA_SCHEMA,
        "src/a.ts": 'import { Pool } from "pg";\nconst pool = new Pool();\n'
                    'export const f = (id: string) => pool.query("SELECT id FROM users WHERE id = $1", [id]);\n',
    }
    plain = run(tmp_path / "x" / "repo", files)
    files["src/b.ts"] = 'import { prisma } from "./db";\nexport const g = () => prisma.user.count();\n'
    both = run(tmp_path / "y" / "repo", files)
    raw_plain = [c for c in plain["call_sites"] if c["file"] == "src/a.ts"]
    raw_both = [c for c in both["call_sites"] if c["file"] == "src/a.ts"]
    assert [c["id"] for c in raw_plain] == [c["id"] for c in raw_both] and len(raw_plain) == 1
    assert "orm" not in raw_both[0] and raw_both[0]["resolution"] == "literal"
    assert [c["sql"] for c in orm(both)] == ['SELECT COUNT(*) FROM "users"']


# ---------------------------------------------------------------------------------------------------- Kysely

KYSELY_MIGRATION = '''
import { Kysely } from "kysely";
export async function up(db: Kysely<unknown>): Promise<void> {
  await db.schema
    .createTable("record")
    .addColumn("uri", "varchar", (col) => col.primaryKey())
    .addColumn("did", "varchar", (col) => col.notNull())
    .addColumn("indexedAt", "varchar", (col) => col.notNull())
    .execute();
  await db.schema.createIndex("record_did_idx").on("record").columns(["did", "indexedAt"]).execute();
  await db.schema.createTable("follow")
    .addColumn("creator", "varchar", (col) => col.notNull())
    .addColumn("subjectDid", "varchar", (col) => col.notNull())
    .addPrimaryKeyConstraint("follow_pkey", ["creator", "subjectDid"])
    .execute();
  await db.schema.alterTable("record").addColumn("takedownRef", "varchar").execute();
}
export async function down(db: Kysely<unknown>): Promise<void> {
  await db.schema.alterTable("record").dropColumn("takedownRef").execute();
  await db.schema.dropTable("record").execute();
}
'''


def kysely(tmp_path: Path, body: str) -> dict:
    return run(tmp_path, {
        "package.json": '{"dependencies": {"kysely": "0.27.0", "pg": "8.0.0"}}',
        "src/db/migrations/001-init.ts": KYSELY_MIGRATION,
        "src/store.ts": 'import { Kysely, sql } from "kysely";\nimport { Pool } from "pg";\ndeclare const db: Kysely<any>;\n' + body,
    })


def test_kysely_schema_builder_defines_tables_columns_keys_and_indexes(tmp_path):
    inv = kysely(tmp_path, "export const x = 1;\n")
    tables = {t["name"]: t for t in inv["tables"]}
    assert set(tables) == {"record", "follow"}
    assert [c["name"] for c in tables["record"]["columns"]] == ["uri", "did", "indexedAt", "takedownRef"]
    assert tables["record"]["primary_key"] == "uri" and tables["follow"]["primary_key"] == "creator, subjectDid"
    assert tables["record"]["indexes"] == [{"name": "record_did_idx", "columns": ["did", "indexedAt"], "unique": False}]
    assert tables["record"]["columns"][1]["type"] == "varchar NOT NULL"


def test_kysely_select_chain_joins_subquery_and_star_expansion(tmp_path):
    inv = kysely(tmp_path, '''
export async function follows(did: string, limit: number) {
  return db
    .selectFrom("follow")
    .innerJoin("record as r", "r.did", "follow.subjectDid")
    .where("follow.creator", "=", did)
    .where("r.uri", "in", db.selectFrom("record").select("uri").where("did", "=", did))
    .where((eb) => eb.or([eb("r.takedownRef", "is", null), eb("r.did", "!=", "x")]))
    .select(["follow.subjectDid as subject", "r.uri"])
    .orderBy("r.indexedAt", "desc")
    .limit(limit)
    .execute();
}
export const all = (did: string) => db.selectFrom("record").selectAll().where("did", "=", did).executeTakeFirst();
export const counts = () => db.selectFrom("record").select((eb) => eb.fn.count("uri").as("n")).groupBy("did").execute();
''')
    s = one(inv, "follows")
    assert s["sql"] == (
        'SELECT "follow"."subjectDid" AS "subject", "r"."uri" FROM "follow" INNER JOIN "record" AS "r" ON "r"."did" = "follow"."subjectDid" '
        'WHERE "follow"."creator" = «did» AND "r"."uri" IN (SELECT "uri" FROM "record" WHERE "did" = «did») '
        'AND ("r"."takedownRef" IS NULL OR "r"."did" <> \'x\') ORDER BY "r"."indexedAt" DESC LIMIT «limit»')
    assert s["orm"] == {"library": "kysely", "model_or_table": "follow", "operation": "select", "confidence": "high"}
    assert s["tables"] == ["follow", "record"] and s["parse_ok"] and s["engine"] == "postgres"
    assert one(inv, "all")["sql"] == 'SELECT "uri", "did", "indexedAt", "takedownRef" FROM "record" WHERE "did" = «did»'
    assert one(inv, "counts")["sql"] == 'SELECT COUNT("uri") AS "n" FROM "record" GROUP BY "did"'
    # the builder used as a subquery is not a site of its own, and counts as translated
    assert lib(inv, "kysely")["calls_seen"] == 4
    assert lib(inv, "kysely")["sites"] == 3 and lib(inv, "kysely")["translated"] == 4


def test_kysely_builder_continued_through_a_variable_and_union(tmp_path):
    inv = kysely(tmp_path, '''
export async function page(did: string, cursor?: string) {
  let qb = db.selectFrom("record").select(["uri", "indexedAt"]).where("did", "=", did);
  qb = qb.orderBy("indexedAt", "desc");
  if (cursor) {
    qb = qb.where("indexedAt", "<", cursor);
  }
  return qb.limit(50).execute();
}
export async function both(a: string, b: string) {
  const first = db.selectFrom("follow").select("subjectDid").where("creator", "=", a);
  return db.selectFrom(first.union(db.selectFrom("follow").select("subjectDid").where("creator", "=", b)).as("u")).selectAll("u").execute();
}
''')
    s = one(inv, "page")
    assert s["sql"] == ('SELECT "uri", "indexedAt" FROM "record" WHERE "did" = «did» AND «optional .where("indexedAt", "<", cursor)» '
                        'ORDER BY "indexedAt" DESC LIMIT 50')
    assert s["parse_ok"] and s["orm"]["confidence"] == "high"
    u = [c for c in orm(inv) if c["symbol"] == "both" and "UNION" in c["sql"]]
    assert len(u) == 1 and u[0]["sql"] == (
        'SELECT "u".* FROM (SELECT "subjectDid" FROM "follow" WHERE "creator" = «a» UNION SELECT "subjectDid" FROM "follow" '
        'WHERE "creator" = «b») AS "u"')
    assert u[0]["parse_ok"] and u[0]["tables"] == ["follow"]


def test_kysely_writes_and_run_time_table(tmp_path):
    inv = kysely(tmp_path, '''
export async function writes(row: any, table: string) {
  await db.insertInto("record").values({ uri: row.uri, did: row.did, indexedAt: sql~now()~ })
    .onConflict((oc) => oc.column("uri").doUpdateSet({ indexedAt: row.at })).returning("uri").execute();
  await db.updateTable("record").set({ takedownRef: "x" }).where("uri", "=", row.uri).execute();
  await db.deleteFrom("follow").where("creator", "=", row.did).where("subjectDid", "in", ["a", "b"]).execute();
  await db.selectFrom(table as any).selectAll().execute();
}
''')
    insert, update, delete = sql_of(inv, "writes")
    assert insert == ('INSERT INTO "record" ("uri", "did", "indexedAt") VALUES («row.uri», «row.did», now()) ON CONFLICT ("uri") '
                      'DO UPDATE SET "indexedAt" = «row.at» RETURNING "uri"')
    assert update == 'UPDATE "record" SET "takedownRef" = \'x\' WHERE "uri" = «row.uri»'
    assert delete == 'DELETE FROM "follow" WHERE "creator" = «row.did» AND "subjectDid" IN (\'a\', \'b\')'
    assert why(inv, "kysely") == {"table chosen at run time": 1}
    assert all(c["parse_ok"] for c in orm(inv))


# ---------------------------------------------------------------------------------------------------- Drizzle

DRIZZLE_SCHEMA = '''
import { pgTable, text, integer, timestamp } from "drizzle-orm/pg-core";
import { relations } from "drizzle-orm";
export const users = pgTable("users", {
  id: text("id").primaryKey(),
  teamId: text("team_id").notNull(),
  email: text("email"),
  createdAt: timestamp("created_at"),
});
export const invoices = pgTable("invoices", {
  id: text("id").primaryKey(),
  userId: text("user_id").notNull(),
  amount: integer("amount"),
  status: text("status"),
});
export const usersRelations = relations(users, ({ many }) => ({ invoices: many(invoices) }));
export const invoicesRelations = relations(invoices, ({ one }) => ({
  user: one(users, { fields: [invoices.userId], references: [users.id] }),
}));
'''


def drizzle(tmp_path: Path, body: str) -> dict:
    return run(tmp_path, {
        "package.json": '{"dependencies": {"drizzle-orm": "0.30.0", "pg": "8.0.0"}}',
        "src/schema.ts": DRIZZLE_SCHEMA,
        "src/queries.ts": 'import { and, eq, inArray, isNull, desc, sql, count } from "drizzle-orm";\n'
                          'import { users, invoices } from "./schema";\ndeclare const db: any;\n' + body,
    })


def test_drizzle_select_join_conditions_list_and_sql_fragment(tmp_path):
    inv = drizzle(tmp_path, '''
export async function open(teamId: string, status?: string) {
  const conditions = [eq(users.teamId, teamId), isNull(users.email)];
  if (status) {
    conditions.push(eq(invoices.status, status));
  }
  return await db
    .select({ id: invoices.id, total: sql<number>~COALESCE(SUM(${invoices.amount}), 0)~ })
    .from(invoices)
    .innerJoin(users, eq(users.id, invoices.userId))
    .where(and(...conditions))
    .groupBy(invoices.id)
    .orderBy(desc(invoices.amount))
    .limit(10);
}
export const all = async (ids: string[]) => await db.select().from(users).where(inArray(users.id, ids));
''')
    s = one(inv, "open")
    assert s["sql"] == (
        'SELECT "invoices"."id", COALESCE(SUM("invoices"."amount"), 0) FROM "invoices" INNER JOIN "users" ON "users"."id" = '
        '"invoices"."user_id" WHERE ("users"."team_id" = «teamId» AND "users"."email" IS NULL AND «optional: eq(invoices.status, status)») '
        'GROUP BY "invoices"."id" ORDER BY "invoices"."amount" DESC LIMIT 10')
    assert s["orm"] == {"library": "drizzle", "model_or_table": "invoices", "operation": "select", "confidence": "high"}
    assert s["tables"] == ["invoices", "users"] and s["parse_ok"] and s["engine"] == "postgres"
    assert one(inv, "all")["sql"] == ('SELECT "users"."id", "users"."team_id", "users"."email", "users"."created_at" FROM "users" '
                                      'WHERE "users"."id" IN («ids»)')


def test_drizzle_writes_and_relational_query(tmp_path):
    inv = drizzle(tmp_path, '''
export async function writes(u: any) {
  await db.insert(users).values({ id: u.id, teamId: u.teamId }).onConflictDoUpdate({ target: users.id, set: { email: u.email } }).returning();
  await db.update(invoices).set({ status: "paid" }).where(and(eq(invoices.userId, u.id), eq(invoices.status, "open")));
  await db.delete(invoices).where(eq(invoices.id, u.invoiceId));
}
export const withInvoices = (id: string) =>
  db.query.users.findFirst({ where: (users, { eq }) => eq(users.id, id), with: { invoices: { columns: { id: true } } } });
''')
    insert, update, delete = sql_of(inv, "writes")
    assert insert == ('INSERT INTO "users" ("id", "team_id") VALUES («u.id», «u.teamId») ON CONFLICT ("id") DO UPDATE SET "email" = «u.email» '
                      'RETURNING "id", "team_id", "email", "created_at"')
    assert update == 'UPDATE "invoices" SET "status" = \'paid\' WHERE "invoices"."user_id" = «u.id» AND "invoices"."status" = \'open\''
    assert delete == 'DELETE FROM "invoices" WHERE "invoices"."id" = «u.invoiceId»'
    q = one(inv, "withInvoices")
    assert q["sql"] == (
        'SELECT "users"."id", "users"."team_id", "users"."email", "users"."created_at", "invoices".* FROM "users" LEFT JOIN LATERAL '
        '(SELECT "invoices"."id" FROM "invoices" WHERE "invoices"."user_id" = "users"."id") AS "invoices" ON TRUE '
        'WHERE "users"."id" = «id» LIMIT 1')
    assert q["orm"]["operation"] == "query.users" and q["parse_ok"]
    assert lib(inv, "drizzle")["translated"] == 4


# ---------------------------------------------------------------------------------------------------- TypeORM

TYPEORM_ENTITIES = '''
import { Column, DeleteDateColumn, Entity, JoinColumn, ManyToOne, OneToMany, PrimaryGeneratedColumn } from "typeorm";

@Entity({ name: "workspace", schema: "core" })
export class WorkspaceEntity {
  @PrimaryGeneratedColumn("uuid") id: string;
  @Column() displayName: string;
  @DeleteDateColumn({ type: "timestamptz" }) deletedAt: Date | null;
  @OneToMany(() => MemberEntity, (member) => member.workspace) members: MemberEntity[];
}

@Entity("member")
export class MemberEntity {
  @PrimaryGeneratedColumn("uuid") id: string;
  @Column({ name: "workspace_id" }) workspaceId: string;
  @Column() role: string;
  @Column() seats: number;
  @ManyToOne(() => WorkspaceEntity, (workspace) => workspace.members)
  @JoinColumn({ name: "workspace_id" })
  workspace: WorkspaceEntity;
}
'''


def typeorm(tmp_path: Path, body: str) -> dict:
    return run(tmp_path, {
        "package.json": '{"dependencies": {"typeorm": "0.3.0", "pg": "8.0.0"}}',
        "src/entities.ts": TYPEORM_ENTITIES,
        "src/service.ts": 'import { In, IsNull, LessThan, Not, Repository, DataSource } from "typeorm";\n'
                          'import { MemberEntity, WorkspaceEntity } from "./entities";\n' + body,
    })


def test_typeorm_repository_finds_with_relations_operators_and_soft_delete(tmp_path):
    inv = typeorm(tmp_path, '''
export class Service {
  constructor(
    private readonly workspaceRepository: Repository<WorkspaceEntity>,
    private readonly memberRepository: Repository<MemberEntity>,
    private readonly dataSource: DataSource,
  ) {}
  one(id: string) { return this.workspaceRepository.findOne({ where: { id }, select: ["id", "displayName"] }); }
  members(ids: string[], max: number) {
    return this.memberRepository.find({
      where: { workspaceId: In(ids), role: Not("guest"), seats: LessThan(max), workspace: { displayName: "acme" } },
      relations: { workspace: true },
      order: { seats: "DESC" },
      take: 5,
    });
  }
  count(id: string) { return this.memberRepository.countBy({ workspaceId: id }); }
  viaManager(id: string) { return this.dataSource.manager.findOneBy(MemberEntity, { id }); }
  viaGet(id: string) { return this.dataSource.getRepository(WorkspaceEntity).exists({ where: { id }, withDeleted: true }); }
}
''')
    assert one(inv, "Service.one")["sql"] == ('SELECT "id", "displayName" FROM "core"."workspace" WHERE "id" = «id» AND "deletedAt" IS NULL LIMIT 1')
    m = one(inv, "Service.members")
    assert m["sql"] == (
        'SELECT "MemberEntity"."id", "MemberEntity"."workspace_id", "MemberEntity"."role", "MemberEntity"."seats", '
        '"MemberEntity__workspace"."id", "MemberEntity__workspace"."displayName", "MemberEntity__workspace"."deletedAt" '
        'FROM "member" AS "MemberEntity" LEFT JOIN "core"."workspace" AS "MemberEntity__workspace" ON '
        '"MemberEntity__workspace"."id" = "MemberEntity"."workspace_id" WHERE "MemberEntity"."workspace_id" IN («ids») '
        'AND "MemberEntity"."role" <> \'guest\' AND "MemberEntity"."seats" < «max» AND "MemberEntity__workspace"."displayName" = \'acme\' '
        'ORDER BY "MemberEntity"."seats" DESC LIMIT 5')
    assert m["orm"]["library"] == "typeorm" and m["orm"]["model_or_table"] == "member" and m["parse_ok"]
    assert m["tables"] == ["member", "core.workspace"] and m["engine"] == "postgres"
    assert one(inv, "Service.count")["sql"] == 'SELECT COUNT(1) FROM "member" WHERE "workspace_id" = «id»'
    assert one(inv, "Service.viaManager")["sql"] == 'SELECT "id", "workspace_id", "role", "seats" FROM "member" WHERE "id" = «id» LIMIT 1'
    assert one(inv, "Service.viaGet")["sql"] == 'SELECT 1 FROM "core"."workspace" WHERE "id" = «id» LIMIT 1'


def test_typeorm_writes_query_builder_and_what_is_counted_not_written(tmp_path):
    inv = typeorm(tmp_path, '''
export class Service {
  constructor(private readonly memberRepository: Repository<MemberEntity>, private readonly workspaceRepository: Repository<WorkspaceEntity>,
              private readonly thingRepository: Repository<UnknownThing>, private readonly otherRepository: any) {}
  async writes(m: any) {
    await this.memberRepository.insert({ workspaceId: m.ws, role: "admin", seats: 1 });
    await this.memberRepository.update({ id: m.id, role: IsNull() }, { role: m.role });
    await this.memberRepository.delete(m.id);
    await this.workspaceRepository.softDelete({ id: m.ws });
    await this.memberRepository.upsert({ id: m.id, role: "x" }, ["id"]);
    await this.memberRepository.increment({ id: m.id }, "seats", 2);
    await this.memberRepository.save(m);
    await this.thingRepository.find({ where: { id: 1 } });
    await this.otherRepository.find({ where: { id: 1 } });
  }
  admins(ws: string) {
    return this.memberRepository
      .createQueryBuilder("member")
      .leftJoinAndSelect("member.workspace", "workspace")
      .where("member.workspaceId = :ws", { ws })
      .andWhere("member.role IN (:...roles)", { roles: ["admin"] })
      .orderBy("member.seats", "DESC")
      .take(10)
      .getMany();
  }
}
''')
    insert, update, delete, soft, upsert, inc = sql_of(inv, "Service.writes")
    assert insert == 'INSERT INTO "member" ("workspace_id", "role", "seats") VALUES («m.ws», \'admin\', 1)'
    assert update == 'UPDATE "member" SET "role" = «m.role» WHERE "id" = «m.id» AND "role" IS NULL'
    assert delete == 'DELETE FROM "member" WHERE "id" = «m.id»'
    assert soft == 'UPDATE "core"."workspace" SET "deletedAt" = CURRENT_TIMESTAMP WHERE "id" = «m.ws» AND "deletedAt" IS NULL'
    assert upsert == 'INSERT INTO "member" ("id", "role") VALUES («m.id», \'x\') ON CONFLICT ("id") DO UPDATE SET "role" = EXCLUDED."role"'
    assert inc == 'UPDATE "member" SET "seats" = "seats" + 2 WHERE "id" = «m.id»'
    qb = one(inv, "Service.admins")
    assert qb["sql"] == (
        'SELECT "member"."id", "member"."workspace_id", "member"."role", "member"."seats", "workspace"."id", "workspace"."displayName", '
        '"workspace"."deletedAt" FROM "member" AS "member" LEFT JOIN "core"."workspace" AS "workspace" ON "workspace"."id" = '
        '"member"."workspace_id" WHERE "member"."workspace_id" = «ws» AND "member"."role" IN («roles») ORDER BY "member"."seats" DESC LIMIT 10')
    assert qb["orm"]["operation"] == "queryBuilder.select" and qb["parse_ok"]
    stats = lib(inv, "typeorm")
    assert stats["calls_seen"] == 10 and stats["translated"] == 7 and stats["sites"] == 7
    assert why(inv, "typeorm") == {
        "save: TypeORM reads the row, then inserts or updates (decided at run time)": 1,
        "entity is not a static @Entity (tables built at run time)": 1,
        "the repository's entity type is not visible here": 1}
    assert all(c["parse_ok"] for c in orm(inv))


def test_typeorm_project_wrapper_with_a_leading_scope_argument(tmp_path):
    inv = typeorm(tmp_path, '''
export class TenantRepository<T> { constructor(private readonly repository: Repository<T>) {} }
export class Service {
  constructor(private readonly memberRepository: TenantRepository<MemberEntity>) {}
  list(workspaceId: string, role: string) { return this.memberRepository.find(workspaceId, { where: { role } }); }
  first(workspace: any, id: string) { return this.memberRepository.findOne(workspace.id, { where: { id } }); }
  add(workspaceId: string) { return this.memberRepository.insert(workspaceId, { role: "admin" }); }
}
''')
    # on an insert the scope is a column of the new row, not a filter
    assert one(inv, "Service.add")["sql"] == 'INSERT INTO "member" ("role", "workspace_id") VALUES (\'admin\', «workspaceId»)'
    # `workspace.id` is the workspace's id (the workspaceId column), never this table's own id
    assert one(inv, "Service.first")["sql"] == (
        'SELECT "id", "workspace_id", "role", "seats" FROM "member" WHERE "workspace_id" = «workspace.id» AND "id" = «id» LIMIT 1')
    s = one(inv, "Service.list")
    assert s["sql"] == 'SELECT "id", "workspace_id", "role", "seats" FROM "member" WHERE "workspace_id" = «workspaceId» AND "role" = «role»'
    assert s["orm"]["confidence"] == "medium" and "`TenantRepository` is the project's wrapper" in s["orm"]["notes"]


def test_kysely_calls_in_a_package_that_does_not_name_kysely_and_query_builder_steps_counted_once(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"private": true, "workspaces": ["packages/*"]}',
        "packages/core/package.json": '{"name": "core", "dependencies": {"kysely": "0.27.0", "pg": "8.0.0"}}',
        "packages/core/src/db.ts": 'import { Kysely } from "kysely";\nexport const q = (db: Kysely<any>) => db.selectFrom("actor").select("did").execute();\n',
        "packages/dev/package.json": '{"name": "dev", "dependencies": {"core": "*"}}',
        "packages/dev/src/seed.ts": 'export const seed = (env: any) => env.db.db.updateTable("actor").set({ handle: null }).where("did", "=", env.did).execute();\n',
        "packages/dz/package.json": '{"name": "dz", "dependencies": {"drizzle-orm": "0.30.0", "pg": "8.0.0"}}',
        "packages/dz/src/schema.ts": DRIZZLE_SCHEMA,
        "packages/dev/src/q.ts": 'export const u = (db: any, id: string) => db.query.users.findFirst({ where: (users, { eq }) => eq(users.id, id) });\n'
                                 'export const other = (api: any) => api.query.things.findMany({ limit: 1 });\n',
        "packages/orm/package.json": '{"name": "orm", "dependencies": {"typeorm": "0.3.0", "pg": "8.0.0"}}',
        "packages/orm/src/entities.ts": TYPEORM_ENTITIES,
        "packages/orm/src/svc.ts": '''
import { Repository } from "typeorm";
import { MemberEntity } from "./entities";
export class Svc {
  constructor(private readonly memberRepository: Repository<MemberEntity>) {}
  demote(ws: string) {
    return this.memberRepository.createQueryBuilder().update().set({ role: "guest" }).where({ workspaceId: ws }).execute();
  }
}
''',
    })
    assert one(inv, "seed")["sql"] == 'UPDATE "actor" SET "handle" = NULL WHERE "did" = «env.did»'
    assert lib(inv, "kysely")["calls_seen"] == 2
    # a relational query on a table of another package's schema; `api.query.things` names no table and is not counted
    assert one(inv, "u")["sql"] == ('SELECT "users"."id", "users"."team_id", "users"."email", "users"."created_at" FROM "users" '
                                    'WHERE "users"."id" = «id» LIMIT 1')
    assert lib(inv, "drizzle")["calls_seen"] == 1
    assert one(inv, "Svc.demote")["sql"] == 'UPDATE "member" SET "role" = \'guest\' WHERE "workspace_id" = «ws»'
    # the builder's .update() is a step of the chain, not a second repository call
    t = lib(inv, "typeorm")
    assert (t["calls_seen"], t["translated"], t["sites"], t["not_translated"], t["reasons"]) == (1, 1, 1, 0, [])


# ---------------------------------------------------------------------------------------------------- others

def test_builder_engine_is_not_assumed_and_unknown_tables_are_counted(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"dependencies": {"kysely": "0.27.0", "drizzle-orm": "0.30.0", "pg": "8.0.0", "@clickhouse/client": "1.0.0"}}',
        "src/ch.ts": '''
import { Kysely } from "kysely";
declare function getClickhouseKysely(): Kysely<any>;
declare const db: Kysely<any>;
export const traces = (projectId: string) =>
  getClickhouseKysely().selectFrom("events as e").select(["e.trace_id"]).where("e.project_id", "=", projectId).execute();
export const plain = (id: string) => db.selectFrom("accounts").select("id").where("id", "=", id).execute();
export const either = (t: boolean) => db.selectFrom(t ? "events_a" : "events_b").selectAll().execute();
''',
        "src/drz.ts": '''
import { eq } from "drizzle-orm";
import { things } from "./elsewhere";
declare const db: any;
export const f = async (id: string) => await db.select().from(things).where(eq(things.id, id));
''',
    })
    # Kysely writes any dialect: the receiver decides here, and with two engines in the package nothing is assumed
    traces = one(inv, "traces")
    assert traces["engine"] == "clickhouse" and traces["engine_basis"] == "receiver"
    assert traces["sql"] == 'SELECT "e"."trace_id" FROM "events" AS "e" WHERE "e"."project_id" = «projectId»'
    assert one(inv, "plain")["engine"] == ""
    assert why(inv, "kysely") == {"table chosen at run time": 1}
    assert why(inv, "drizzle") == {
        "the table object is not a pgTable / mysqlTable / sqliteTable definition that could be read": 1}
    assert len(orm(inv)) == 2


def test_sequelize_with_no_visible_model_is_counted_with_its_reason(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "6.0.0"}}',
        "src/models.ts": 'export const f = (User: any) => User.findAll({ where: { id: 1 } });\nexport const g = (U: any) => U.findByPk(1);\n',
    })
    assert orm(inv) == []
    q = lib(inv, "sequelize")
    assert (q["calls_seen"], q["translated"], q["sites"], q["not_translated"]) == (2, 0, 0, 2)
    assert why(inv, "sequelize") == {"the receiver's model is not visible here": 2}


def test_orm_limits_are_settings(tmp_path):
    body = '''
export const load = (id: string) => prisma.user.findUnique({ where: { id: aVeryLongExpressionName.withAnotherPart.andOneMore(id) },
  include: { posts: { include: { comments: true } } } });
'''
    wide = prisma(tmp_path / "a", body)
    assert len(orm(wide)) == 3
    files = {"package.json": '{"dependencies": {"@prisma/client": "5.0.0"}}', "prisma/schema.prisma": PRISMA_SCHEMA,
             "src/repo.ts": 'import { PrismaClient } from "@prisma/client";\nconst prisma = new PrismaClient();\n' + body}
    narrow = run(tmp_path / "b", files, settings={"orm_max_relation_depth": 1, "orm_marker_chars": 20})
    assert len(orm(narrow)) == 2 and "«aVeryLongExpression…»" in orm(narrow)[0]["sql"]
    from codecop.discover import orm_ts
    discover(tmp_path / "a")
    assert orm_ts.SETTINGS == orm_ts.DEFAULTS        # one run's settings do not leak into the next
