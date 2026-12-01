from pathlib import Path

from codecop.discover import discover

BT = "`"


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path)


def sites(inv: dict, **where) -> list[dict]:
    where.setdefault("language", "typescript")
    return [c for c in inv["call_sites"] if all(c[k] == v for k, v in where.items())]


def one(inv: dict, needle: str) -> dict:
    hits = [c for c in sites(inv) if needle in (c["sql"] or c["expr"])]
    assert len(hits) == 1, [(c["file"], c["line"], c["sql"]) for c in hits]
    return hits[0]


def test_pg_query_literal_template_and_symbol(tmp_path):
    inv = run(tmp_path, {"src/users.ts": '''
import { Pool } from "pg";
const pool = new Pool();

export class UserStore {
  async byId(id: string) {
    const res = await pool.query<{ id: string }>("SELECT id, name FROM users WHERE id = $1", [id]);
    return res.rows[0];
  }
  async page(tenant: string, limit: number) {
    return pool.query(~SELECT * FROM users WHERE tenant_id = '${tenant}' LIMIT ${limit} OFFSET 20~);
  }
}

export const countUsers = async () => {
  const { rows } = await pool.query({ text: "SELECT count(*) FROM users", values: [] });
  return rows;
};

export async function notSql(client: any) {
  await client.query("not sql at all");
  await client.get("/api/users");
}
'''})
    by_id, page, count = sites(inv, kind="call")
    assert by_id["sql"] == "SELECT id, name FROM users WHERE id = $1" and by_id["resolution"] == "literal"
    assert by_id["sink"] == "pool.query" and by_id["symbol"] == "UserStore.byId" and by_id["known_sink"]
    assert by_id["engine"] == "postgres" and by_id["statement"] == "select" and by_id["tables"] == ["users"]
    assert by_id["line"] == 7
    assert page["sql"] == "SELECT * FROM users WHERE tenant_id = '«tenant»' LIMIT «limit» OFFSET 20"
    assert page["resolution"] == "template" and "offset_paging" in page["flags"] and "select_star" in page["flags"]
    assert count["symbol"] == "countUsers" and count["sql"] == "SELECT count(*) FROM users"
    assert not sites(inv, kind="sql_string")


def test_tagged_templates_bind_values_and_inline_fragments(tmp_path):
    inv = run(tmp_path, {"db.ts": '''
import postgres from "postgres";
const sql = postgres();

export async function activeUsers(orgId: string, since: Date) {
  return sql<{ id: string }[]>~
    SELECT id FROM users WHERE org_id = ${orgId} AND seen_at > ${since}
  ~;
}

export async function dynamic(table: string, ids: string[]) {
  const filter = sql~AND id IN ${sql(ids)}~;
  return sql~SELECT * FROM ${sql(table)} WHERE deleted_at IS NULL ${filter} ORDER BY ${sql.unsafe("created_at")}~;
}

export async function fromOrders() {
  return sql~SELECT * FROM ${sql("orders")} LIMIT 5~;
}
'''})
    active = one(inv, "seen_at")
    assert active["sql"].strip() == "SELECT id FROM users WHERE org_id = «orgId» AND seen_at > «since»"
    assert active["sink"] == "sql" and active["known_sink"] and active["engine"] == "postgres"
    assert active["tables"] == ["users"] and active["resolution"] == "template"
    dyn = one(inv, "deleted_at")
    assert dyn["sql"] == "SELECT * FROM «sql(table)» WHERE deleted_at IS NULL AND id IN «sql(ids)» ORDER BY created_at"
    orders = one(inv, "LIMIT 5")
    assert orders["sql"] == "SELECT * FROM orders LIMIT 5" and orders["tables"] == ["orders"]
    assert len(sites(inv)) == 3          # the fragment is part of `dynamic`, not a site of its own


def test_prisma_raw_tagged_unsafe_and_fragments(tmp_path):
    inv = run(tmp_path, {
        "prisma/schema.prisma": '''
datasource db {
  provider = "postgresql"
  url      = env("DATABASE_URL")
}

model User {
  id    String @id
  email String @unique
  posts Post[]
  @@index([email])
  @@map("users")
}

model Post {
  id       String @id
  authorId String @map("author_id")
  title    String
  @@index([authorId, title], map: "post_author_title")
}
''',
        "src/repo.ts": '''
import { Prisma, PrismaClient } from "@prisma/client";
const prisma = new PrismaClient();

export async function search(term: string, projectId?: string) {
  const filter = projectId ? Prisma.sql~AND p.project_id = ${projectId}~ : Prisma.empty;
  const rows = await prisma.$queryRaw<
    { id: string }[]
  >~
    SELECT p.id FROM "Post" p JOIN users u ON u.id = p.author_id
    WHERE p.title ILIKE ${term} ${filter}
  ~;
  await prisma.$executeRawUnsafe("DELETE FROM users WHERE email = $1", term);
  await prisma.$queryRaw(Prisma.sql~SELECT 1 FROM users WHERE id = ${term}~);
  await prisma.user.findMany({ where: { email: term } });
  await prisma.post.count();
  return rows;
}
'''})
    q = one(inv, "ILIKE")
    assert q["sink"] == "prisma.$queryRaw" and q["engine"] == "postgres" and q["tables"] == ["Post", "users"]
    assert "WHERE p.title ILIKE «term» AND p.project_id = «projectId»" in q["sql"]
    d = one(inv, "DELETE FROM users")
    assert d["sink"] == "prisma.$executeRawUnsafe" and d["statement"] == "delete" and d["resolution"] == "literal"
    w = one(inv, "SELECT 1 FROM users")
    assert w["sink"] == "prisma.$queryRaw" and w["sql"] == "SELECT 1 FROM users WHERE id = «term»"
    assert len([s for s in sites(inv) if s["resolution"] != "orm"]) == 3      # the two model calls are ORM sites (test_orm_ts.py)
    assert inv["summary"]["orm_calls"] == {"prisma": 2}
    tables = {t["name"]: t for t in inv["tables"]}
    assert set(tables) == {"users", "Post"}
    assert [c["name"] for c in tables["Post"]["columns"]] == ["id", "author_id", "title"]
    assert tables["Post"]["indexes"] == [{"name": "post_author_title", "columns": ["author_id", "title"], "unique": False}]
    assert {"name": "", "columns": ["email"], "unique": True} in tables["users"]["indexes"]
    assert tables["users"]["primary_key"] == "id"


def test_clickhouse_client_query_command_insert_and_wrapper(tmp_path):
    inv = run(tmp_path, {
        "src/ch.ts": '''
import { createClient } from "@clickhouse/client";
export const client = createClient({});

export async function queryClickhouse<T>(opts: { query: string; params?: Record<string, unknown> }): Promise<T[]> {
  const res = await client.query({ query: opts.query, query_params: opts.params, format: "JSONEachRow" });
  return res.json();
}

export async function streamClickhouse<T>(opts: { query: string }) {
  return queryClickhouse<T>({ ...opts });
}

export async function setup() {
  await client.command({ query: "CREATE TABLE IF NOT EXISTS events (id String, ts DateTime) ENGINE = MergeTree ORDER BY ts" });
  await client.insert({ table: "events", values: [{ id: "1" }], format: "JSONEachRow" });
}
''',
        "src/traces.ts": '''
import { queryClickhouse, streamClickhouse } from "./ch";
import { TRACE_COLUMNS, TABLES } from "./constants";

export const getTraces = async (projectId: string, limit: number) => {
  const query = ~
    SELECT ${TRACE_COLUMNS}
    FROM ${TABLES.traces} FINAL
    WHERE project_id = {projectId: String}
    LIMIT {limit: Int32}~;
  return queryClickhouse<{ id: string }>({ query, params: { projectId, limit } });
};

export const stream = (q: string) => streamClickhouse({ query: "SELECT count() FROM events WHERE ts > now() - 60" });
''',
        "src/constants.ts": '''
export const TRACE_COLUMNS = "id, name, timestamp";
export const TABLES = { traces: "traces", scores: "scores" } as const;
'''})
    traces = one(inv, "project_id")
    assert traces["sink"] == "queryClickhouse" and traces["known_sink"] and traces["kind"] == "call"
    assert "SELECT id, name, timestamp\n    FROM traces FINAL" in traces["sql"]
    assert traces["engine"] == "clickhouse" and traces["tables"] == ["traces"] and "final" in traces["flags"]
    assert traces["symbol"] == "getTraces" and traces["resolution"] == "constant"
    stream = one(inv, "count()")
    assert stream["sink"] == "streamClickhouse" and stream["known_sink"]
    ddl = one(inv, "CREATE TABLE")
    assert ddl["sink"] == "client.command" and ddl["statement"] == "ddl" and ddl["engine"] == "clickhouse"
    ins = one(inv, "INSERT INTO")
    assert ins["sql"] == "INSERT INTO events FORMAT JSONEachRow" and ins["sink"] == "client.insert"
    assert ins["statement"] == "insert" and ins["tables"] == ["events"]
    wrapper = [c for c in sites(inv) if c["resolution"] == "parameter"]
    assert [w["symbol"] for w in wrapper] == ["queryClickhouse"]
    assert "queryClickhouse" in inv["summary"]["typescript"]["wrappers"]
    assert [t["name"] for t in inv["tables"]] == ["events"] and inv["tables"][0]["engine"] == "MergeTree"


def test_loops_and_variables(tmp_path):
    inv = run(tmp_path, {"jobs.js": '''
const mysql = require("mysql2/promise");
const db = mysql.createPool({});

async function perUser(users) {
  for (const u of users) {
    await db.execute("SELECT * FROM orders WHERE user_id = ?", [u.id]);
  }
  await Promise.all(users.map(async (u) => {
    await db.query("UPDATE users SET seen = 1 WHERE id = ?", [u.id]);
  }));
  users.forEach((u) => db.query("DELETE FROM sessions WHERE user_id = ?", [u.id]));
  await db.transaction(async (tx) => {
    await tx.query("SELECT 1 FROM users WHERE id = 1");
  });
}

async function report(filters) {
  let sql = "SELECT id, total FROM invoices WHERE 1 = 1";
  if (filters.paid) {
    sql += " AND paid = 1";
  }
  sql += " ORDER BY created_at DESC";
  const [rows] = await db.query(sql);
  const callback = async () => db.query("SELECT 2 FROM invoices");
  return rows;
}

module.exports = { perUser, report };
'''})
    loop = {c["sql"].split(" WHERE")[0]: c for c in sites(inv)}
    assert loop["SELECT * FROM orders"]["in_loop"] and loop["UPDATE users SET seen = 1"]["in_loop"]
    assert loop["DELETE FROM sessions"]["in_loop"]
    assert not loop["SELECT 1 FROM users"]["in_loop"]
    assert loop["SELECT * FROM orders"]["engine"] == "mysql" and loop["SELECT * FROM orders"]["symbol"] == "perUser"
    rep = one(inv, "invoices WHERE")
    assert rep["sql"] == "SELECT id, total FROM invoices WHERE 1 = 1 AND paid = 1 ORDER BY created_at DESC"
    assert rep["resolution"] == "constant" and rep["symbol"] == "report" and not rep["in_loop"]
    assert one(inv, "SELECT 2")["symbol"] == "report.callback"


def test_sqlite_knex_typeorm_drizzle_kysely_and_orm_counts(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"name": "app", "dependencies": {"typeorm": "1", "kysely": "1", "drizzle-orm": "1", "knex": "1"}}',
        "src/lite.ts": '''
import Database from "better-sqlite3";
const db = new Database("x.db");
export function init() {
  db.exec("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)");
  return db.prepare("SELECT body FROM notes WHERE id = ?").get(1);
}
''',
        "src/knex.ts": '''
import knex from "knex";
const db = knex({ client: "pg" });
export async function stats() {
  const top = await db.raw("select user_id, count(*) from orders group by user_id limit ?", [10]);
  await db("orders").where({ id: 1 }).first();
  return top;
}
''',
        "src/orm.ts": '''
import { DataSource, Repository } from "typeorm";
import { sql as dsql } from "drizzle-orm";
import { sql, Kysely } from "kysely";

export class Reports {
  constructor(private readonly dataSource: DataSource, private readonly userRepository: Repository<any>, private db: Kysely<any>, private dz: any) {}

  async run() {
    await this.dataSource.query(~SELECT id FROM "workspace" WHERE "deletedAt" IS NULL~);
    await this.userRepository.find({ where: { id: 1 } });
    await this.userRepository.createQueryBuilder("u").getMany();
    await this.db.selectFrom("person").selectAll().execute();
    const r = await sql<{ n: number }>~SELECT count(*) AS n FROM person WHERE age > ${18}~.execute(this.db);
    await this.dz.execute(dsql~SELECT * FROM accounts WHERE id = ${1}~);
    await this.dz.select().from(accounts).where(eq(accounts.id, 1));
    const ageFilter = sql<boolean>~age > 18~;
    return r;
  }
}
'''})
    assert one(inv, "notes WHERE")["engine"] == "sqlite" and one(inv, "notes WHERE")["sink"] == "db.prepare"
    assert one(inv, "CREATE TABLE")["statement"] == "ddl"
    assert one(inv, "from orders")["sink"] == "db.raw"
    ws = one(inv, "workspace")
    assert ws["sink"] == "this.dataSource.query" and ws["symbol"] == "Reports.run" and ws["tables"] == ["workspace"]
    ky = one(inv, "FROM person")
    assert ky["sink"] == "sql" and ky["sql"] == "SELECT count(*) AS n FROM person WHERE age > «18»"
    dz = one(inv, "accounts")
    assert dz["sink"] == "this.dz.execute" and dz["sql"] == "SELECT * FROM accounts WHERE id = «1»"
    assert len([s for s in sites(inv) if s["resolution"] != "orm"]) == 6      # builder calls are ORM sites (test_orm_ts.py)
    assert inv["summary"]["orm_calls"] == {"typeorm": 2, "kysely": 1, "drizzle": 1, "knex": 1}
    assert inv["summary"]["typescript"]["sql_fragments"] == 1


def test_constants_helpers_and_loose_strings(tmp_path):
    inv = run(tmp_path, {
        "src/queries/index.ts": 'export * from "./users";\nexport { ORDERS_SQL as ordersSql } from "./orders";\n',
        "src/queries/users.ts": '''
export const USERS_BY_ORG = ~SELECT id FROM users WHERE org_id = $1~;
export const QUERIES = {
  latest: "SELECT id FROM users ORDER BY created_at DESC LIMIT 1",
};
export function buildSearch(term: string) {
  return ~SELECT id FROM users WHERE name ILIKE '%${term}%'~;
}
''',
        "src/queries/orders.ts": 'export const ORDERS_SQL = "SELECT id FROM orders WHERE status = $1";\n',
        "src/service.ts": '''
import { Client } from "pg";
import { USERS_BY_ORG, QUERIES, buildSearch, ordersSql } from "./queries";
const client = new Client();

export async function load(org: string) {
  await client.query(USERS_BY_ORG, [org]);
  await client.query(QUERIES.latest);
  await client.query(buildSearch(org));
  await client.query(ordersSql, ["open"]);
  const unused = "SELECT a FROM loose_table WHERE b = 1";
  console.log("SELECT x FROM logged_only WHERE y = 2");
  await audit("INSERT INTO audit_log (who) VALUES ($1)", org);
}
'''})
    rows = sites(inv, file="src/service.ts")
    by_table = {c["tables"][0]: c for c in rows}
    assert by_table["users"]["resolution"] in ("constant", "template")
    assert {c["sql"] for c in rows if c["known_sink"]} == {
        "SELECT id FROM users WHERE org_id = $1", "SELECT id FROM users ORDER BY created_at DESC LIMIT 1",
        "SELECT id FROM users WHERE name ILIKE '%«term»%'", "SELECT id FROM orders WHERE status = $1"}
    assert by_table["loose_table"]["kind"] == "sql_string" and not by_table["loose_table"]["known_sink"]
    assert by_table["audit_log"]["kind"] == "call" and by_table["audit_log"]["sink"] == "audit"
    assert "logged_only" not in by_table
    # the constants are reported where they are used, not again where they are defined
    assert not [c for c in sites(inv) if c["file"].startswith("src/queries/") and c["kind"] == "sql_string"
                and "ILIKE" not in c["sql"]]


def test_skips_tests_generated_minified_and_declarations(tmp_path):
    big = "var a=1;" + "x('SELECT a FROM bundled WHERE b = 1');" * 2000
    inv = run(tmp_path, {
        "src/app.ts": 'import { Pool } from "pg";\nconst p = new Pool();\nexport const f = () => p.query("SELECT 1 FROM real_table");\n',
        "src/app.test.ts": 'import { Pool } from "pg";\nconst p = new Pool();\nit("x", async () => { await p.query("SELECT 1 FROM test_table"); });\n',
        "src/types.d.ts": 'declare const q = "SELECT 1 FROM declared_table";\n',
        "src/generated/client.ts": 'export const q = "SELECT a FROM generated_table WHERE b = 1";\n',
        "public/app.min.js": 'x("SELECT a FROM minified WHERE b = 1");\n',
        "public/vendor.js": big,
    })
    got = {c["tables"][0]: c for c in sites(inv)}
    assert set(got) == {"real_table", "test_table"}
    assert got["test_table"]["is_test"] and not got["real_table"]["is_test"]
    skipped = inv["summary"]["typescript"]["files_skipped"]
    assert skipped == {"generated_or_build_path": 3, "minified": 1}


def test_fingerprint_is_stable_when_lines_move(tmp_path):
    body = 'import { Pool } from "pg";\nconst p = new Pool();\nexport async function f(id) {\n  return p.query(~SELECT a FROM t WHERE id = ${id}~);\n}\n'
    first = run(tmp_path, {"a.ts": body})
    second = run(tmp_path, {"a.ts": "// moved\n\n" + body})
    (a,), (b,) = sites(first), sites(second)
    assert a["id"] == b["id"] and a["line"] != b["line"] and a["sql_hash"] == b["sql_hash"]


def test_drizzle_and_typeorm_schema(tmp_path):
    inv = run(tmp_path, {
        "src/schema.ts": '''
import { pgTable, serial, text, integer, index, uniqueIndex } from "drizzle-orm/pg-core";

export const accounts = pgTable("accounts", {
  id: serial("id").primaryKey(),
  ownerId: integer("owner_id").notNull(),
  email: text("email"),
  plain: text(),
}, (t) => [index("accounts_owner_idx").on(t.ownerId), uniqueIndex("accounts_email_key").on(t.email)]);
''',
        "src/workspace.entity.ts": '''
import { Entity, Column, PrimaryGeneratedColumn, Index } from "typeorm";

@Entity({ name: "workspace", schema: "core" })
@Index("IDX_WORKSPACE_NAME", ["displayName"])
export class WorkspaceEntity {
  @PrimaryGeneratedColumn("uuid")
  id: string;

  @Column({ name: "display_name", type: "text" })
  displayName: string;

  @Column({ nullable: true })
  @Index()
  subdomain?: string;
}
'''})
    tables = {t["name"]: t for t in inv["tables"]}
    acc = tables["accounts"]
    assert [c["name"] for c in acc["columns"]] == ["id", "owner_id", "email", "plain"]
    assert acc["primary_key"] == "id"
    assert {"name": "accounts_owner_idx", "columns": ["owner_id"], "unique": False} in acc["indexes"]
    assert {"name": "accounts_email_key", "columns": ["email"], "unique": True} in acc["indexes"]
    ws = tables["workspace"]
    assert [c["name"] for c in ws["columns"]] == ["id", "display_name", "subdomain"]
    assert {"name": "IDX_WORKSPACE_NAME", "columns": ["display_name"], "unique": False} in ws["indexes"]
    assert {"name": "", "columns": ["subdomain"], "unique": False} in ws["indexes"]


def test_branches_compiled_queries_namespace_helpers_and_builder_fragments(tmp_path):
    inv = run(tmp_path, {
        "src/plans.ts": '''
export const STATES = Object.freeze({ active: "active", done: "done" });
export function fetchNext(schema: string) {
  return ~SELECT id FROM ${schema}.job WHERE state < '${STATES.active}' ORDER BY id LIMIT 1~;
}
''',
        "src/manager.ts": '''
import { Pool } from "pg";
import * as plans from "./plans";
import { chSql } from "./chsql";
const db = new Pool();

export async function next(schema: string) {
  return db.query(plans.fetchNext(schema));
}

export async function stats(byDay: boolean, limit?: number) {
  let sql;
  if (byDay) {
    sql = "SELECT day, count(*) FROM stats_daily GROUP BY day";
  } else {
    sql = "SELECT hour, count(*) FROM stats_hourly GROUP BY hour";
  }
  await db.query(sql);
  const count = limit ? ~SELECT count(*) FROM (SELECT 1 FROM job LIMIT ${limit}) t~ : "SELECT count(*) FROM job";
  await db.query(count);
  const compiled = chSql~SELECT name FROM queue WHERE name = ${{ String: "x" }}~;
  await db.query({ text: compiled.sql, values: compiled.params });
  const inner = sql2~(SELECT max(id) FROM job)~;
  const cond = sql2~EXISTS (SELECT 1 FROM job WHERE id = 1)~;
}
''',
        "src/chsql.ts": 'export const chSql = (s: TemplateStringsArray, ...v: unknown[]) => ({ sql: s.join("?"), params: v });\n',
    })
    nxt = one(inv, "ORDER BY id")
    assert nxt["sql"] == "SELECT id FROM «schema».job WHERE state < 'active' ORDER BY id LIMIT 1"
    assert nxt["file"] == "src/manager.ts" and nxt["sink"] == "db.query" and nxt["symbol"] == "next"
    ran = [c for c in sites(inv, symbol="stats") if c["sink"] == "db.query"]
    assert {c["tables"][0] for c in ran} == {"stats_daily", "stats_hourly", "job", "queue"}
    assert len([c for c in ran if c["tables"] == ["job"]]) == 2       # both arms of ? :
    assert one(inv, "FROM queue")["sql"] == 'SELECT name FROM queue WHERE name = «{ String: "x" }»'
    assert not sites(inv, file="src/plans.ts")       # reported where it runs
