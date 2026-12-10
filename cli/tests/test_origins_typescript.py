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
export async function plans(org) { return pool.query("SELECT 1 FROM plans WHERE org_id = $1", [org]); }
export async function rename(id) { return pool.query("UPDATE plans SET name = $2 WHERE id = $1", [id]); }
''',
        "src/plans.ts": '''
import { createRoute, OpenAPIHono } from "@hono/zod-openapi";
import { plans, rename } from "./queries";
import { actionClient } from "./safe-action";
const listRoute = createRoute({ method: "get", path: "/{org}/plans", responses: {} });
export const app = new OpenAPIHono().openapi(listRoute, async (c) => c.json(await plans(c.req.param("org"))));
export const renamePlan = actionClient.schema(schema).action(async ({ parsedInput }) => rename(parsedInput.id));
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
    assert names(site(inv, "FROM plans")) == ["GET /:org/plans"]           # Hono OpenAPI: the route object's method and path
    renamed = site(inv, "UPDATE plans")                                     # next-safe-action, not a commander command
    assert names(renamed) == ["ACTION renamePlan"] and kinds(renamed) == {"http"}
    seed = site(inv, "INSERT INTO users")
    assert names(seed) == ["node tools/seed.ts"] and kinds(seed) == {"cli"} and seed["role"] in ("script", "tooling")
    only = site(inv, "only_tested")
    assert only["origins"] == [] and only["test_origin_count"] == 1 and not only["is_test"]
    assert {e["kind"] for e in inv["entry_points"]} >= {"job", "http", "cli"}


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
