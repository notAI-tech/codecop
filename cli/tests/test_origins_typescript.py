from pathlib import Path

from codecop.discover import discover

BT = "`"


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path)


def site(inv: dict, needle: str) -> dict:
    hits = [c for c in inv["call_sites"] if needle in (c["sql"] or "")]
    assert len(hits) == 1, f"{needle}: {len(hits)} sites"
    return hits[0]


def names(s: dict) -> list[str]:
    return sorted(o["name"] for o in s["origins"])


def kinds(s: dict) -> set[str]:
    return {o["kind"] for o in s["origins"]}


DB = '''
import { Pool } from "pg";
export const pool = new Pool();
'''


def test_express_routes_router_prefix_class_methods_and_imports(tmp_path):
    inv = run(tmp_path, {
        "src/db.ts": DB,
        "src/repo/index.ts": 'export * from "./users";\nexport { default as orders } from "./orders";\n',
        "src/repo/users.ts": '''
import { pool } from "../db";

export class UserRepo {
  async byId(id: string) {
    return pool.query("SELECT id FROM users WHERE id = $1", [id]);
  }
  static async all() {
    return pool.query("SELECT id FROM users ORDER BY id");
  }
}

export const countUsers = async () => pool.query("SELECT count(*) FROM users");
export const unusedQuery = async () => pool.query("SELECT 1 FROM never_called");
''',
        "src/repo/orders.ts": '''
import { pool } from "../db";
export default async function listOrders(userId: string) {
  return pool.query("SELECT id FROM orders WHERE user_id = $1", [userId]);
}
''',
        "src/services/user.ts": '''
import { UserRepo, countUsers, orders } from "../repo";

export class UserService {
  constructor(private readonly repo: UserRepo) {}

  async profile(id: string) {
    const user = await this.repo.byId(id);
    const o = await orders(id);
    return { user, o };
  }

  stats = async () => {
    return this.helper();
  };

  private async helper() {
    return countUsers();
  }
}
''',
        "src/routes/users.ts": '''
import { Router } from "express";
import { UserService } from "../services/user";
import { UserRepo } from "../repo";

const router = Router();
const service = new UserService(new UserRepo());

router.get("/:id", async (req, res) => {
  res.json(await service.profile(req.params.id));
});
router.get("/", listAll);
router.post("/stats", requireAuth, (req, res) => service.stats().then((r) => res.json(r)));

async function listAll(req, res) {
  res.json(await UserRepo.all());
}

export default router;
''',
        "src/app.ts": '''
import express from "express";
import usersRouter from "./routes/users";

const app = express();
app.use("/api/users", usersRouter);
app.get("/health", (req, res) => res.send("ok"));
app.listen(3000);
''',
    })
    by_id = site(inv, "users WHERE id")
    assert names(by_id) == ["GET /api/users/:id"] and by_id["origins"][0]["hops"] == 2
    assert by_id["role"] == "app" and by_id["role_basis"] == "entry_point"
    assert names(site(inv, "FROM orders")) == ["GET /api/users/:id"]
    assert names(site(inv, "users ORDER BY")) == ["GET /api/users"]
    assert names(site(inv, "count(*) FROM users")) == ["POST /api/users/stats"]
    assert site(inv, "never_called")["origins"] == []
    listed = {e["name"]: e for e in inv["entry_points"]}
    assert listed["GET /api/users/:id"]["sites"] == 2 and listed["GET /health"]["sites"] == 0


def test_nestjs_controller_resolver_cron_processor_and_injection(tmp_path):
    inv = run(tmp_path, {
        "src/workspace.service.ts": '''
import { Injectable } from "@nestjs/common";
import { DataSource } from "typeorm";

@Injectable()
export class WorkspaceService {
  constructor(private readonly dataSource: DataSource) {}

  async findOne(id: string) {
    return this.dataSource.query(~SELECT * FROM "workspace" WHERE id = $1~, [id]);
  }

  async purge() {
    return this.dataSource.query(~DELETE FROM "workspace" WHERE "deletedAt" < now()~);
  }

  async stats() {
    return this.dataSource.query(~SELECT count(*) FROM "workspaceMember"~);
  }

  async sync(id: string) {
    return this.dataSource.query(~UPDATE "workspace" SET "syncedAt" = now() WHERE id = $1~, [id]);
  }
}
''',
        "src/workspace.controller.ts": '''
import { Controller, Get, Post, Param } from "@nestjs/common";
import { WorkspaceService } from "./workspace.service";

@Controller("workspaces")
export class WorkspaceController {
  constructor(private readonly workspaceService: WorkspaceService) {}

  @Get(":id")
  async get(@Param("id") id: string) {
    return this.workspaceService.findOne(id);
  }

  @Post()
  @UseGuards(AuthGuard)
  create() {
    return null;
  }
}
''',
        "src/workspace.resolver.ts": '''
import { Resolver, Query } from "@nestjs/graphql";
import { WorkspaceService } from "./workspace.service";

@Resolver()
export class WorkspaceResolver {
  constructor(private readonly workspaceService: WorkspaceService) {}

  @Query(() => Number)
  async workspaceStats() {
    return this.workspaceService.stats();
  }
}
''',
        "src/jobs.ts": '''
import { Cron } from "@nestjs/schedule";
import { Processor, WorkerHost } from "@nestjs/bullmq";
import { WorkspaceService } from "./workspace.service";

export class CleanupCron {
  constructor(private readonly workspaceService: WorkspaceService) {}

  @Cron("0 3 * * *")
  async nightly() {
    await this.workspaceService.purge();
  }
}

@Processor("workspace-sync")
export class SyncProcessor extends WorkerHost {
  constructor(private readonly workspaceService: WorkspaceService) { super(); }

  async process(job: any) {
    await this.workspaceService.sync(job.data.id);
  }
}
''',
    })
    assert names(site(inv, 'FROM "workspace" WHERE id')) == ["GET /workspaces/:id"]
    assert names(site(inv, "workspaceMember")) == ["GRAPHQL WorkspaceResolver.workspaceStats"]
    purge = site(inv, "DELETE FROM")
    assert names(purge) == ["0 3 * * *"] and kinds(purge) == {"job"} and purge["role"] == "job"
    sync = site(inv, "UPDATE")
    assert names(sync) == ["workspace-sync"] and kinds(sync) == {"job"}
    assert "POST /workspaces" in {e["name"] for e in inv["entry_points"]}


def test_next_route_handlers_api_routes_pages_and_server_actions(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"name": "web"}',
        "tsconfig.json": '{ "compilerOptions": { "baseUrl": ".", "paths": { "@/*": ["./src/*"] } } } // comment\n',
        "src/lib/db.ts": DB,
        "src/lib/bookings.ts": '''
import { pool } from "@/lib/db";

export const getBooking = async (id: string) => pool.query("SELECT * FROM bookings WHERE id = $1", [id]);
export async function createBooking(data: any) {
  return pool.query("INSERT INTO bookings (id) VALUES ($1)", [data.id]);
}
export async function listTeams() {
  return pool.query("SELECT id FROM teams ORDER BY name");
}
export async function listEvents() {
  return pool.query("SELECT id FROM event_types WHERE hidden = false");
}
export async function renameTeam(id: string, name: string) {
  return pool.query("UPDATE teams SET name = $2 WHERE id = $1", [id, name]);
}
''',
        "src/app/api/bookings/[id]/route.ts": '''
import { getBooking, createBooking } from "@/lib/bookings";

export async function GET(req: Request, { params }: { params: { id: string } }) {
  return Response.json(await getBooking(params.id));
}

const post = async (req: Request) => Response.json(await createBooking(await req.json()));
export const POST = withAuth(post);
''',
        "src/app/(dashboard)/teams/page.tsx": '''
import { listTeams } from "@/lib/bookings";

export default async function TeamsPage() {
  const teams = await listTeams();
  return <ul>{teams.rows.map((t) => <li key={t.id}>{t.id}</li>)}</ul>;
}
''',
        "src/pages/api/events/index.ts": '''
import { listEvents } from "@/lib/bookings";

async function handler(req, res) {
  res.json(await listEvents());
}

export default withMiddleware(handler);
''',
        "src/app/actions.ts": '''
"use server";
import { renameTeam } from "@/lib/bookings";

export async function renameTeamAction(id: string, name: string) {
  await renameTeam(id, name);
}
''',
    })
    assert names(site(inv, "SELECT * FROM bookings")) == ["GET /api/bookings/[id]"]
    assert names(site(inv, "INSERT INTO bookings")) == ["POST /api/bookings/[id]"]
    assert names(site(inv, "FROM teams ORDER BY")) == ["GET /teams"]
    assert names(site(inv, "event_types")) == ["ANY /api/events"]
    assert names(site(inv, "UPDATE teams")) == ["ACTION renameTeamAction"]
    assert all(s["role"] == "app" for s in inv["call_sites"])


def test_trpc_procedures_nested_routers_and_dynamic_import(tmp_path):
    inv = run(tmp_path, {
        "src/db.ts": DB,
        "src/server/trpc.ts": '''
import { initTRPC } from "@trpc/server";
const t = initTRPC.create();
export const router = t.router;
export const publicProcedure = t.procedure;
export const authedProcedure = t.procedure.use(isAuthed);
''',
        "src/server/routers/bookings/get.handler.ts": '''
import { pool } from "../../../db";
export const getHandler = async ({ ctx, input }) => {
  return pool.query("SELECT * FROM bookings WHERE uid = $1", [input.uid]);
};
export default getHandler;
''',
        "src/server/routers/bookings/_router.ts": '''
import { z } from "zod";
import { pool } from "../../../db";
import { authedProcedure, router } from "../../trpc";

export const bookingsRouter = router({
  get: authedProcedure.input(z.object({ uid: z.string() })).query(async ({ ctx, input }) => {
    const { getHandler } = await import("./get.handler");
    return getHandler({ ctx, input });
  }),
  cancel: authedProcedure
    .input(z.object({ uid: z.string() }))
    .mutation(async ({ input }) => {
      await pool.query("UPDATE bookings SET status = 'cancelled' WHERE uid = $1", [input.uid]);
    }),
});
''',
        "src/server/routers/_app.ts": '''
import { router, publicProcedure } from "../trpc";
import { bookingsRouter } from "./bookings/_router";
import { pool } from "../../db";

const viewerRouter = router({
  bookings: bookingsRouter,
  me: publicProcedure.query(() => pool.query("SELECT id FROM users WHERE id = current_user_id()")),
});

export const appRouter = router({ viewer: viewerRouter });
''',
    })
    assert names(site(inv, "SELECT * FROM bookings")) == ["TRPC viewer.bookings.get"]
    assert names(site(inv, "UPDATE bookings")) == ["TRPC viewer.bookings.cancel"]
    assert names(site(inv, "current_user_id")) == ["TRPC viewer.me"]
    assert kinds(site(inv, "UPDATE bookings")) == {"http"}


def test_workers_cron_fastify_plugins_scripts_and_tests(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"name": "svc", "scripts": {"seed": "tsx tools/seed.ts", "start": "node dist/server.js"}}',
        "src/db.ts": DB,
        "src/queries.ts": '''
import { pool } from "./db";
export const TOTALS_SQL = "SELECT sum(amount) FROM invoices WHERE org_id = $1";
export async function ingest(job) { return pool.query("INSERT INTO events (id) VALUES ($1)", [job.id]); }
export async function rollup() { return pool.query("INSERT INTO rollups SELECT * FROM events"); }
export async function expire() { return pool.query("DELETE FROM sessions WHERE expires_at < now()"); }
export async function totals(org) { return pool.query(TOTALS_SQL, [org]); }
export async function seedUsers() { return pool.query("INSERT INTO users (id) VALUES (1)"); }
export async function onMail(msg) { return pool.query("UPDATE mail SET seen = true WHERE id = $1", [msg.id]); }
export async function tested() { return pool.query("SELECT 1 FROM only_tested"); }
''',
        "src/worker.ts": '''
import { Worker } from "bullmq";
import cron from "node-cron";
import { ingest, rollup, expire, onMail } from "./queries";

export const ingestWorker = new Worker("ingest-queue", async (job) => {
  await ingest(job);
}, { connection });

cron.schedule("*/5 * * * *", rollup);
setInterval(() => { expire(); }, 60_000);

class Mailer {
  register(queue: string, processor: (msg: unknown) => Promise<unknown>) {
    return new Worker(queue, processor);
  }
}
new Mailer().register("mail-queue", onMail);
''',
        "src/server.ts": '''
import Fastify from "fastify";
import { totals } from "./queries";

async function billingRoutes(fastify) {
  fastify.get("/totals/:org", async (req) => totals(req.params.org));
}

const app = Fastify();
app.register(billingRoutes, { prefix: "/billing" });
app.listen({ port: 3000 });
''',
        "tools/seed.ts": '''
import { seedUsers } from "../src/queries";

async function main() {
  await seedUsers();
}
main();
''',
        "src/queries.test.ts": '''
import { tested } from "./queries";
it("works", async () => { await tested(); });
''',
    })
    ingest = site(inv, "INSERT INTO events (id)")
    assert names(ingest) == ["ingest-queue"] and kinds(ingest) == {"job"} and ingest["role"] == "job"
    assert names(site(inv, "INSERT INTO rollups")) == ["*/5 * * * *"]
    assert kinds(site(inv, "DELETE FROM sessions")) == {"job"}
    mail = site(inv, "UPDATE mail")           # `register(queue, processor)` wraps `new Worker(queue, processor)`
    assert names(mail) == ["mail-queue"] and kinds(mail) == {"job"}
    assert names(site(inv, "sum(amount)")) == ["GET /billing/totals/:org"]
    seed = site(inv, "INSERT INTO users")
    assert names(seed) == ["node tools/seed.ts"] and kinds(seed) == {"cli"} and seed["role"] in ("script", "tooling")
    only = site(inv, "only_tested")
    assert only["origins"] == [] and only["test_origin_count"] == 1 and not only["is_test"]
    assert {e["kind"] for e in inv["entry_points"]} >= {"job", "http", "cli"}


def test_object_repositories_commonjs_and_ambiguous_names(tmp_path):
    inv = run(tmp_path, {
        "db.js": 'const { Pool } = require("pg");\nmodule.exports = new Pool();\n',
        "repo.js": '''
const pool = require("./db");

const findUser = (id) => pool.query("SELECT id FROM users WHERE id = $1", [id]);
async function saveUser(u) { return pool.query("UPDATE users SET name = $2 WHERE id = $1", [u.id, u.name]); }

module.exports = { findUser, save: saveUser };
''',
        "cache.js": '''
const pool = require("./db");
exports.cacheRepo = {
  async get(key) { return pool.query("SELECT v FROM cache WHERE k = $1", [key]); },
  warm: async () => pool.query("SELECT k FROM cache LIMIT 100"),
};
''',
        "server.js": '''
const express = require("express");
const repo = require("./repo");
const { cacheRepo } = require("./cache");
const app = express();

app.get("/users/:id", async (req, res) => {
  res.json(await repo.findUser(req.params.id));
});
app.put("/users/:id", async (req, res) => {
  res.json(await repo.save(req.body));
});
app.get("/warm", async (req, res) => {
  const other = makeThing();
  await other.get("x");
  res.json(await cacheRepo.warm());
});
module.exports = app;
''',
    })
    assert names(site(inv, "SELECT id FROM users")) == ["GET /users/:id"]
    assert names(site(inv, "UPDATE users")) == ["PUT /users/:id"]
    assert names(site(inv, "LIMIT 100")) == ["GET /warm"]
    assert site(inv, "SELECT v FROM cache")["origins"] == []        # `other.get()` is not followed by name


def test_sql_constant_traced_to_the_function_that_uses_it(tmp_path):
    inv = run(tmp_path, {
        "src/report.ts": '''
import express from "express";
const app = express();

const REPORT_SQL = ~
  SELECT day, count(*) FROM visits GROUP BY day
~;

async function report(req, res) {
  res.json(await runSomewhere(REPORT_SQL));
}

app.get("/report", report);
''',
    })
    s = site(inv, "FROM visits")
    assert s["kind"] == "sql_string" and names(s) == ["GET /report"]


def test_wrapped_functions_bound_methods_containers_and_command_classes(tmp_path):
    inv = run(tmp_path, {
        "src/db.ts": DB,
        "src/repo.ts": '''
import { pool } from "./db";

export class BookingRepo {
  async total(id: string) { return pool.query("SELECT sum(minutes) FROM bookings WHERE event_id = $1", [id]); }
  async busy(id: string) { return pool.query("SELECT 1 FROM busy_times WHERE user_id = $1", [id]); }
}
export function getBookingRepo(): BookingRepo { return new BookingRepo(); }
export const cachedPlans = cache(async () => pool.query("SELECT id FROM plans WHERE active"));
const helpers = {
  rawCount: (t: string) => pool.query("SELECT count(*) FROM audit_rows"),
};
export default helpers;
''',
        "src/limits.ts": '''
import { BookingRepo, getBookingRepo, cachedPlans } from "./repo";
import helpers from "./repo";

export class LimitsService {
  constructor(private readonly deps: { repo: BookingRepo }) {}

  check = withReporting(this._check.bind(this), "check");

  async _check(id: string) {
    await getBookingRepo().busy(id);
    const repo = container.get<BookingRepo>(TOKENS.repo);
    return repo.total(id);
  }
}

export async function plansPage() {
  const { rawCount } = helpers;
  await rawCount("x");
  return cachedPlans();
}
''',
        "src/routes.ts": '''
import express from "express";
import { LimitsService } from "./limits";
import { plansPage } from "./limits";

const app = express();
const limits = new LimitsService({ repo: null });
app.get("/limits/:id", async (req, res) => res.json(await limits.check(req.params.id)));
app.get("/plans", async (req, res) => res.json(await plansPage()));
''',
        "src/commands/upgrade.ts": '''
import { pool } from "../db";

@RegisteredInstanceCommand("2.0.0", 1)
export class AddFlagCommand {
  async up() {
    await pool.query("UPDATE settings SET flag = true WHERE flag IS NULL");
  }
}
''',
    })
    assert names(site(inv, "FROM bookings")) == ["GET /limits/:id"]
    assert names(site(inv, "FROM busy_times")) == ["GET /limits/:id"]
    assert names(site(inv, "FROM plans")) == ["GET /plans"]
    assert names(site(inv, "FROM audit_rows")) == ["GET /plans"]
    cmd = site(inv, "UPDATE settings")
    assert names(cmd) == ["AddFlagCommand"] and kinds(cmd) == {"cli"}
