"""Origins: which entry point reaches a call site, and the role of the code it lives in."""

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
    assert len(hits) == 1, [(c["file"], c["line"], c["sql"]) for c in hits]
    return hits[0]


def names(s: dict) -> list[str]:
    return [o["name"] for o in s["origins"]]


def kinds(s: dict) -> set[str]:
    return {o["kind"] for o in s["origins"]}


def entry(inv: dict, name: str) -> dict:
    hits = [e for e in inv["entry_points"] if e["name"] == name]
    assert len(hits) == 1, [e["name"] for e in inv["entry_points"]]
    return hits[0]


# --------------------------------------------------------------------------- Python

PY_STORE = '''
async def tenant_counts(client, tenant):
    return await client.query("SELECT count() FROM logs WHERE tenant_id = {t:String}", parameters={"t": tenant})

async def date_range(client):
    return await client.query("SELECT min(ts), max(ts) FROM logs")

class Store:
    def __init__(self, client):
        self.client = client

    def purge(self, tenant):
        self._delete(tenant)

    def _delete(self, tenant):
        self.client.command("ALTER TABLE logs DELETE WHERE tenant_id = 'x'")
'''


def test_python_blacksheep_registration_call_and_hops(tmp_path):
    inv = run(tmp_path, {
        "svc/store.py": PY_STORE,
        "svc/handlers/logs.py": '''
from store import tenant_counts, date_range

async def _cached_counts(client, tenant):
    return await tenant_counts(client, tenant)

async def v2_logs(request):
    await _cached_counts(request.client, "t")
    return await date_range(request.client)

async def v2_health(request):
    return "ok"
''',
        "svc/app.py": '''
from blacksheep import Application
from handlers.logs import v2_logs, v2_health

app = Application()
app.router.add_get("/v2/logs", v2_logs)
app.router.add_get("/health", v2_health)
''',
    })
    s = site(inv, "SELECT count() FROM logs")
    assert s["role"] == "app" and s["role_basis"] == "entry_point"
    assert s["origins"] == [{"kind": "http", "name": "GET /v2/logs", "file": "svc/app.py", "line": 6, "hops": 2}]
    assert s["origin_count"] == 1
    assert site(inv, "SELECT min(ts)")["origins"][0]["hops"] == 1
    assert entry(inv, "GET /v2/logs")["sites"] == 2
    assert entry(inv, "GET /v2/logs")["symbol"] == "v2_logs"
    assert entry(inv, "GET /health")["sites"] == 0
    # nothing reaches the delete: no origin is better than a guessed one
    d = site(inv, "ALTER TABLE logs DELETE")
    assert d["origins"] == [] and d["origin_count"] == 0
    assert inv["summary"]["origins"]["entry_points"]["http"] == 2


def test_python_route_decorators_wrapped_handler_and_prefix(tmp_path):
    inv = run(tmp_path, {
        "api/main.py": '''
from fastapi import APIRouter, FastAPI
import db

app = FastAPI()
router = APIRouter(prefix="/v1")
BASE = "/reports"

@router.get("/users/{user_id}")
async def get_user(user_id: str):
    return db.fetch_user(user_id)

@app.route("/legacy", methods=["POST", "PUT"])
def legacy():
    return db.fetch_legacy()

def timed(name, handler):
    async def inner(request):
        return await handler(request)
    return inner

async def report(request):
    return db.fetch_report()

app.router.add_post(BASE + "/run", timed("report", report))
''',
        "api/db.py": '''
def fetch_user(conn, user_id):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))

def fetch_legacy(conn):
    return conn.execute("SELECT * FROM legacy_rows")

def fetch_report(conn):
    return conn.execute("SELECT * FROM report_rows")
''',
    })
    assert names(site(inv, "FROM users")) == ["GET /v1/users/{user_id}"]
    assert names(site(inv, "FROM legacy_rows")) == ["POST|PUT /legacy"]
    assert names(site(inv, "FROM report_rows")) == ["POST /reports/run"]


def test_python_temporal_celery_nats_and_background_loop(tmp_path):
    inv = run(tmp_path, {
        "worker/flows.py": '''
import asyncio
from temporalio import activity, workflow
from celery import shared_task

@workflow.defn(name="NightlyRollup")
class Rollup:
    @workflow.run
    async def run(self, day):
        await workflow.execute_activity(load_day, day)

@activity.defn
async def load_day(day):
    return CONN.execute("SELECT * FROM daily_totals WHERE day = ?", (day,))

@shared_task
def reindex():
    CONN.execute("SELECT * FROM reindex_queue")

async def on_event(msg):
    CONN.execute("INSERT INTO events_seen (id) VALUES (?)", (msg.id,))

async def refresh_loop():
    while True:
        CONN.execute("SELECT * FROM refresh_state")
        await asyncio.sleep(5)

async def one_shot():
    CONN.execute("SELECT * FROM one_shot_rows")

async def start(js):
    await js.subscribe("events.>", cb=on_event)
    asyncio.create_task(refresh_loop())
    asyncio.create_task(one_shot())
''',
    })
    s = site(inv, "FROM daily_totals")
    assert s["origins"][0] == {"kind": "activity", "name": "load_day", "file": "worker/flows.py", "line": 13, "hops": 0}
    assert s["role"] == "job"
    assert {e["name"] for e in inv["entry_points"] if e["kind"] == "workflow"} == {"NightlyRollup"}
    assert kinds(site(inv, "FROM reindex_queue")) == {"job"}
    ev = site(inv, "INSERT INTO events_seen")
    assert ev["origins"][0]["kind"] == "consumer" and ev["origins"][0]["name"] == "events.>"
    assert names(site(inv, "FROM refresh_state")) == ["refresh_loop"]
    assert site(inv, "FROM one_shot_rows")["origins"] == []     # started once, not a loop, and nothing calls start()


def test_python_scripts_main_guard_and_module_level(tmp_path):
    inv = run(tmp_path, {
        "scripts/backfill.py": '''
import sqlite3

def copy_rows(conn):
    conn.execute("INSERT INTO new_rows SELECT * FROM old_rows")

if __name__ == "__main__":
    copy_rows(sqlite3.connect("x.db"))
''',
        "helper_scripts/poke.py": '''
import sqlite3
conn = sqlite3.connect("x.db")
conn.execute("SELECT * FROM poked_rows")
''',
        "service/run.py": '''
import uvicorn, sqlite3

def warm(conn):
    conn.execute("SELECT * FROM warm_rows")

if __name__ == "__main__":
    warm(sqlite3.connect("x.db"))
    uvicorn.run("service.app:app")
''',
        "service/lib.py": '''
def lonely(conn):
    conn.execute("SELECT * FROM lonely_rows")
''',
    })
    s = site(inv, "INSERT INTO new_rows")
    # scripts/backfill.py: a backfill runs once, so its path gives it the migration role (runsonce.py)
    assert s["role"] == "migration" and s["role_basis"] == "path"
    assert s["origins"] == [{"kind": "cli", "name": "python scripts/backfill.py", "file": "scripts/backfill.py", "line": 7, "hops": 1}]
    p = site(inv, "FROM poked_rows")
    assert p["role"] == "script" and kinds(p) == {"cli"} and p["origins"][0]["hops"] == 0
    w = site(inv, "FROM warm_rows")
    assert w["role"] == "app" and w["role_basis"] == "entry_point" and kinds(w) == {"main"}
    # no origin: the role comes from the code around it
    lonely = site(inv, "FROM lonely_rows")
    assert lonely["origins"] == [] and lonely["role"] == "app" and lonely["role_basis"] == "path"


def test_python_tests_keep_is_test_and_do_not_count_as_app_origins(tmp_path):
    inv = run(tmp_path, {
        "app/store.py": '''
def load(conn):
    return conn.execute("SELECT * FROM loaded_rows")
''',
        "tests/test_store.py": '''
from app.store import load

def seed(conn):
    conn.execute("INSERT INTO loaded_rows VALUES (1)")

def test_load(conn):
    seed(conn)
    load(conn)
''',
    })
    s = site(inv, "SELECT * FROM loaded_rows")
    assert s["is_test"] is False and s["role"] != "test"
    assert s["origins"] == [] and s["origin_count"] == 0 and s["test_origin_count"] == 1
    t = site(inv, "INSERT INTO loaded_rows")
    assert t["is_test"] is True and t["role"] == "test"
    assert t["origins"] == [{"kind": "test", "name": "tests/test_store.py::test_load", "file": "tests/test_store.py", "line": 7, "hops": 1}]
    assert all((c["role"] == "test") == c["is_test"] for c in inv["call_sites"])


def test_python_ambiguous_names_are_not_followed(tmp_path):
    inv = run(tmp_path, {
        "app/a.py": '''
class Cache:
    def get(self, key):
        return CONN.execute("SELECT * FROM cache_rows WHERE k = ?", (key,))

class Repo:
    def expensive_lookup(self, key):
        return CONN.execute("SELECT * FROM lookup_rows WHERE k = ?", (key,))
''',
        "app/b.py": '''
from fastapi import FastAPI
from a import Repo
app = FastAPI()

@app.get("/x")
def handler(request):
    request.headers.get("x")          # a dict .get: must not resolve to Cache.get
    return request.state.repo.expensive_lookup("k")
''',
    })
    assert site(inv, "FROM cache_rows")["origins"] == []
    assert names(site(inv, "FROM lookup_rows")) == ["GET /x"]


def test_python_flask_django_aiohttp_starlette_apscheduler(tmp_path):
    inv = run(tmp_path, {
        "web/views.py": '''
def flask_view():
    return CONN.execute("SELECT * FROM flask_rows")

def django_view(request):
    return CONN.execute("SELECT * FROM django_rows")

async def aio_view(request):
    return CONN.execute("SELECT * FROM aio_rows")

async def star_view(request):
    return CONN.execute("SELECT * FROM star_rows")

def tick():
    CONN.execute("SELECT * FROM tick_rows")
''',
        "web/wiring.py": '''
from aiohttp import web
from django.urls import path
from starlette.routing import Route
from views import flask_view, django_view, aio_view, star_view, tick

app.add_url_rule("/flask", view_func=flask_view, methods=["GET"])
urlpatterns = [path("django/", django_view)]
aio.add_routes([web.post("/aio", aio_view)])
routes = [Route("/star", star_view, methods=["GET"])]
scheduler.add_job(tick, "interval", minutes=5)
''',
    })
    assert names(site(inv, "FROM flask_rows")) == ["GET /flask"]
    assert names(site(inv, "FROM django_rows")) == ["ANY django/"]
    assert names(site(inv, "FROM aio_rows")) == ["POST /aio"]
    assert names(site(inv, "FROM star_rows")) == ["GET /star"]
    t = site(inv, "FROM tick_rows")
    assert kinds(t) == {"job"} and t["role"] == "job"


# --------------------------------------------------------------------------- Rust

def test_rust_axum_routes_nest_and_method_chain(tmp_path):
    inv = run(tmp_path, {
        "Cargo.toml": '[package]\nname = "svc"\n',
        "src/main.rs": '''
mod routes;
mod store;

#[tokio::main]
async fn main() {
    let pool = store::connect().await;
    store::migrate(&pool).await;
    let app = axum::Router::new().nest("/api", routes::router()).with_state(pool);
    axum::serve(listener, app).await.unwrap();
}
''',
        "src/routes.rs": '''
use axum::{routing::{get, post}, Router};
use crate::store;

const USERS_PATH: &str = "/users";

pub fn router() -> Router<Pool> {
    Router::new()
        .route(USERS_PATH, get(list_users).post(create_user))
        .route("/users/{id}", get(get_user))
}

async fn list_users(State(pool): State<Pool>) -> Json<Vec<User>> {
    Json(store::list_users(&pool).await)
}

async fn create_user(State(pool): State<Pool>) -> Json<User> {
    Json(store::insert_user(&pool).await)
}

async fn get_user(State(pool): State<Pool>) -> Json<User> {
    let repo = store::Repo { pool };
    Json(repo.load_user(1).await)
}
''',
        "src/store.rs": '''
pub async fn connect() -> Pool { todo!() }

pub async fn migrate(pool: &Pool) {
    sqlx::query("CREATE TABLE IF NOT EXISTS users (id INT)").execute(pool).await.unwrap();
}

pub async fn list_users(pool: &Pool) -> Vec<User> {
    sqlx::query_as("SELECT id, name FROM users ORDER BY id").fetch_all(pool).await.unwrap()
}

pub async fn insert_user(pool: &Pool) -> User {
    sqlx::query_as("INSERT INTO users (name) VALUES ($1) RETURNING id, name").fetch_one(pool).await.unwrap()
}

pub struct Repo { pub pool: Pool }

impl Repo {
    pub async fn load_user(&self, id: i64) -> User {
        self.fetch_by_id(id).await
    }

    async fn fetch_by_id(&self, id: i64) -> User {
        sqlx::query_as("SELECT id, name FROM users WHERE id = $1").bind(id).fetch_one(&self.pool).await.unwrap()
    }
}
''',
    })
    assert names(site(inv, "SELECT id, name FROM users ORDER BY id")) == ["GET /api/users"]
    assert names(site(inv, "INSERT INTO users")) == ["POST /api/users"]
    s = site(inv, "WHERE id = $1")
    # the handler calls `load_user` on a receiver whose type is not known: matched by name, and said so
    assert s["origins"] == [{"kind": "http", "name": "GET /api/users/{id}", "file": "src/routes.rs", "line": 10, "hops": 2,
                             "verified": False, "via": {"kind": "name", "method": "Repo::load_user", "implementations": 1,
                                                        "hop": 2, "guessed_hops": 1}}]
    assert s["role"] == "app"
    m = site(inv, "CREATE TABLE IF NOT EXISTS users")
    assert kinds(m) == {"main"} and m["role"] == "app" and m["role_basis"] == "entry_point"
    assert m["origins"][0]["name"] == "main svc" or m["origins"][0]["name"].startswith("main")


def test_rust_utoipa_routes_macro_spawned_loop_and_tests(tmp_path):
    inv = run(tmp_path, {
        "crates/api/Cargo.toml": '[package]\nname = "app-api"\n',
        "crates/api/src/lib.rs": '''
pub mod notes;
pub mod jobs;
''',
        "crates/api/src/notes.rs": '''
use utoipa_axum::{router::OpenApiRouter, routes};
use app_domain::notes::{count_notes, NotesRepo};

pub fn openapi_router() -> OpenApiRouter<AppState> {
    OpenApiRouter::new().routes(routes!(get_notes, update_note))
}

#[utoipa::path(
    get,
    path = "/admin/v2/notes",
    responses((status = 200, body = Notes))
)]
async fn get_notes(State(state): State<AppState>) -> Result<Json<Notes>, ApiError> {
    let (a, b) = tokio::try_join!(count_notes(&state.pool), NotesRepo::recent(&state.pool))?;
    Ok(Json(Notes { a, b }))
}

#[utoipa::path(put, path = "/admin/v2/notes/{id}")]
async fn update_note(State(state): State<AppState>) -> Result<(), ApiError> {
    app_domain::notes::mark_seen(&state.pool).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn counts() {
        sqlx::query("INSERT INTO notes (id) VALUES (1)").execute(&pool()).await.unwrap();
        count_notes(&pool()).await.unwrap();
    }
}
''',
        "crates/api/src/jobs.rs": '''
pub fn start(pool: Pool) {
    tokio::spawn(retention_loop(pool.clone()));
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(Duration::from_secs(60));
        loop {
            tick.tick().await;
            sqlx::query("DELETE FROM sessions WHERE expires_at < now()").execute(&pool).await.ok();
        }
    });
}

async fn retention_loop(pool: Pool) {
    loop {
        sqlx::query("DELETE FROM event_log WHERE at < now() - interval '90 days'").execute(&pool).await.ok();
        tokio::time::sleep(Duration::from_secs(3600)).await;
    }
}
''',
        "crates/domain/Cargo.toml": '[package]\nname = "app-domain"\n',
        "crates/domain/src/lib.rs": "pub mod notes;\n",
        "crates/domain/src/notes.rs": '''
pub async fn count_notes(pool: &Pool) -> Result<i64, Error> {
    sqlx::query_scalar("SELECT count(*) FROM notes").fetch_one(pool).await
}

pub async fn mark_seen(pool: &Pool) -> Result<(), Error> {
    sqlx::query("UPDATE notes SET seen = true").execute(pool).await.map(|_| ())
}

pub struct NotesRepo;

impl NotesRepo {
    pub async fn recent(pool: &Pool) -> Result<Vec<Note>, Error> {
        sqlx::query_as("SELECT id FROM notes ORDER BY at DESC LIMIT 10").fetch_all(pool).await
    }
}
''',
    })
    c = site(inv, "SELECT count(*) FROM notes")
    assert names(c) == ["GET /admin/v2/notes"] and c["origins"][0]["hops"] == 1
    assert c["test_origin_count"] == 1 and c["origin_count"] == 1
    assert names(site(inv, "ORDER BY at DESC")) == ["GET /admin/v2/notes"]
    assert names(site(inv, "UPDATE notes SET seen")) == ["PUT /admin/v2/notes/{id}"]
    t = site(inv, "INSERT INTO notes")
    assert t["is_test"] and t["role"] == "test" and kinds(t) == {"test"}
    a = site(inv, "DELETE FROM event_log")
    assert a["origins"] == [{"kind": "job", "name": "retention_loop", "file": "crates/api/src/jobs.rs", "line": 3, "hops": 0}]
    assert a["role"] == "job"
    b = site(inv, "DELETE FROM sessions")
    assert names(b) == ["start (spawned loop)"] and b["role"] == "job"
    assert len([e for e in inv["entry_points"] if e["kind"] == "http"]) == 2


def test_rust_actix_attribute_and_external_method_names(tmp_path):
    inv = run(tmp_path, {
        "src/main.rs": '''
use actix_web::{get, App, HttpServer};

struct Cache;
impl Cache {
    fn insert(&self, k: &str) {
        sqlx::query("INSERT INTO cache_rows (k) VALUES ($1)");
    }
}

#[get("/items/{id}")]
async fn item(pool: Data<Pool>) -> impl Responder {
    let mut seen = std::collections::HashSet::new();
    seen.insert("x");                       // a HashSet insert: must not resolve to Cache::insert
    sqlx::query("SELECT * FROM items WHERE id = $1").fetch_one(pool.get_ref()).await
}

#[actix_web::main]
async fn main() -> std::io::Result<()> {
    HttpServer::new(|| App::new().service(item)).bind("0.0.0.0:80")?.run().await
}
''',
    })
    assert names(site(inv, "FROM items")) == ["GET /items/{id}"]
    assert site(inv, "INSERT INTO cache_rows")["origins"] == []


# --------------------------------------------------------------------------- Go

GO_MOD = "module example.com/svc\n\ngo 1.22\n"


def test_go_net_http_patterns_wrappers_and_struct_fields(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "main.go": '''package main

import (
	"net/http"

	"example.com/svc/internal/api"
	"example.com/svc/internal/store"
)

func main() {
	st := store.Open()
	st.Migrate()
	mux := http.NewServeMux()
	api.Register(mux, api.Deps{Store: st})
	http.ListenAndServe(":80", mux)
}
''',
        "internal/api/api.go": '''package api

import (
	"net/http"

	"example.com/svc/internal/store"
)

const root = "/api/activity"

type Deps struct {
	Store *store.Store
}

func requireAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) { next(w, r) }
}

func Register(mux *http.ServeMux, deps Deps) {
	mux.HandleFunc("GET "+root, requireAuth(deps.list))
	mux.HandleFunc("GET "+root+"/{event_id}", requireAuth(deps.event))
	mux.HandleFunc("GET /api/health", func(w http.ResponseWriter, r *http.Request) {
		deps.Store.Ping(r.Context())
	})
	handle := func(pattern string, h http.HandlerFunc) { mux.HandleFunc(pattern, requireAuth(h)) }
	handle("POST "+root+"/export", deps.export)
}

func (d Deps) list(w http.ResponseWriter, r *http.Request) {
	d.Store.ListEvents(r.Context())
}

func (d Deps) event(w http.ResponseWriter, r *http.Request) {
	d.Store.LoadEvent(r.Context(), r.PathValue("event_id"))
}

func (d Deps) export(w http.ResponseWriter, r *http.Request) {
	d.Store.ExportEvents(r.Context())
}
''',
        "internal/store/store.go": '''package store

import (
	"context"
	"database/sql"
)

type Store struct{ db *sql.DB }

func Open() *Store { return &Store{} }

func (s *Store) Migrate() {
	s.db.Exec("CREATE TABLE IF NOT EXISTS events (id TEXT)")
}

func (s *Store) Ping(ctx context.Context) {
	s.db.QueryRowContext(ctx, "SELECT 1 FROM events LIMIT 1")
}

func (s *Store) ListEvents(ctx context.Context) {
	s.db.QueryContext(ctx, "SELECT id FROM events ORDER BY id")
}

func (s *Store) LoadEvent(ctx context.Context, id string) {
	s.db.QueryRowContext(ctx, "SELECT id FROM events WHERE id = $1", id)
}

func (s *Store) ExportEvents(ctx context.Context) {
	s.db.QueryContext(ctx, "SELECT id FROM events WHERE exported = false")
}
''',
        "internal/store/store_test.go": '''package store

import "testing"

func TestList(t *testing.T) {
	s := Open()
	s.db.Exec("INSERT INTO events (id) VALUES ('a')")
	s.ListEvents(nil)
}
''',
    })
    s = site(inv, "ORDER BY id")
    assert s["origins"] == [{"kind": "http", "name": "GET /api/activity", "file": "internal/api/api.go", "line": 20, "hops": 1}]
    assert s["test_origin_count"] == 1
    assert names(site(inv, "WHERE id = $1")) == ["GET /api/activity/{event_id}"]
    assert names(site(inv, "SELECT 1 FROM events")) == ["GET /api/health"]
    assert names(site(inv, "exported = false")) == ["POST /api/activity/export"]
    m = site(inv, "CREATE TABLE IF NOT EXISTS events")
    assert m["origins"] == [{"kind": "main", "name": "main .", "file": "main.go", "line": 10, "hops": 1}] or kinds(m) == {"main"}
    assert m["role"] == "app"
    t = site(inv, "INSERT INTO events")
    assert t["role"] == "test" and t["is_test"] and names(t) == ["internal/store/store_test.go::TestList"]


def test_go_temporal_registration_struct_activities_and_cron(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "cmd/worker/main.go": '''package main

import (
	"go.temporal.io/sdk/activity"
	"go.temporal.io/sdk/worker"
	"go.temporal.io/sdk/workflow"

	"example.com/svc/rollup"
)

const rollupActivity = "rollup.Step"

func main() {
	w := worker.New(nil, "q", worker.Options{})
	a := &rollup.Activities{}
	w.RegisterWorkflowWithOptions(rollup.Workflow, workflow.RegisterOptions{Name: rollup.WorkflowName})
	w.RegisterActivityWithOptions(a.Step, activity.RegisterOptions{Name: rollupActivity})
	w.RegisterActivity(&rollup.Maintenance{})
	c := cron.New()
	c.AddFunc("@every 1h", rollup.Sweep)
	go rollup.Heartbeat()
	w.Run(nil)
}
''',
        "rollup/rollup.go": '''package rollup

import (
	"context"
	"database/sql"
	"time"

	"go.temporal.io/sdk/workflow"
)

const WorkflowName = "nightly-rollup"

var db *sql.DB

type Activities struct{}

type Maintenance struct{}

func Workflow(ctx workflow.Context) error {
	var a *Activities
	return workflow.ExecuteActivity(ctx, a.Step).Get(ctx, nil)
}

func (a *Activities) Step(ctx context.Context) error {
	return loadDay(ctx)
}

func loadDay(ctx context.Context) error {
	_, err := db.QueryContext(ctx, "SELECT day FROM daily_totals")
	return err
}

func (m *Maintenance) Vacuum(ctx context.Context) error {
	_, err := db.ExecContext(ctx, "DELETE FROM daily_totals WHERE day < now()")
	return err
}

func (m *Maintenance) helper() {}

func Sweep() {
	db.Exec("DELETE FROM sweep_rows")
}

func Heartbeat() {
	for {
		db.Exec("UPDATE heartbeat SET at = now()")
		time.Sleep(time.Minute)
	}
}
''',
    })
    s = site(inv, "SELECT day FROM daily_totals")
    assert [(o["kind"], o["name"], o["hops"]) for o in s["origins"]] == [
        ("activity", "rollup.Step", 1), ("workflow", "nightly-rollup", 2)]
    assert s["role"] == "job" and s["role_basis"] == "entry_point"
    v = site(inv, "DELETE FROM daily_totals")
    assert kinds(v) == {"activity"} and v["origins"][0]["hops"] == 0
    assert kinds(site(inv, "DELETE FROM sweep_rows")) == {"job"}
    h = site(inv, "UPDATE heartbeat")       # the loop is a job; main is also listed because it starts the goroutine
    assert [(o["kind"], o["name"]) for o in h["origins"]] == [("job", "Heartbeat"), ("main", "main cmd/worker")]
    assert h["role"] == "job"


def test_go_chi_gin_gorilla_prefixes(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "routes.go": '''package web

func setup(r chi.Router, g *gin.Engine, m *mux.Router) {
	r.Route("/api", func(r chi.Router) {
		r.Get("/users", listUsers)
	})
	v1 := g.Group("/v1")
	v1.POST("/orders", createOrder)
	m.HandleFunc("/legacy", legacy).Methods("PUT")
}

func listUsers(w http.ResponseWriter, r *http.Request) { db.Query("SELECT * FROM chi_users") }
func createOrder(c *gin.Context)                        { db.Exec("INSERT INTO gin_orders VALUES (1)") }
func legacy(w http.ResponseWriter, r *http.Request)    { db.Query("SELECT * FROM gorilla_legacy") }
''',
    })
    assert names(site(inv, "FROM chi_users")) == ["GET /api/users"]
    assert names(site(inv, "INTO gin_orders")) == ["POST /v1/orders"]
    assert names(site(inv, "FROM gorilla_legacy")) == ["PUT /legacy"]


def test_go_external_receiver_is_not_resolved_by_name(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "a.go": '''package web

import "github.com/redis/go-redis/v9"

type Repo struct{ rdb *redis.Client }

type Audit struct{}

func (a *Audit) Publish(ctx context.Context, channel string, message string) {
	db.Exec("INSERT INTO audit_published (c) VALUES ($1)", channel)
}

func handler(w http.ResponseWriter, r *http.Request) {
	repo := &Repo{}
	repo.rdb.Publish(r.Context(), "c", "m")
	db.Query("SELECT * FROM handled_rows")
}

func init() { http.HandleFunc("/h", handler) }
''',
    })
    assert names(site(inv, "FROM handled_rows")) == ["ANY /h"]
    assert site(inv, "INTO audit_published")["origins"] == []


# --------------------------------------------------------------------------- Java

def test_java_spring_mappings_interfaces_scheduled_and_listeners(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/com/x/ReportController.java": '''package com.x;

@RestController
@RequestMapping(path = "/reports")
public class ReportController {
    private final ReportService reportService;
    @Autowired private JdbcTemplate jdbc;

    @RequestMapping(value = "/query", method = RequestMethod.GET, produces = "application/json")
    public List<Row> query(@RequestParam String tenant) {
        return reportService.loadReports(tenant);
    }

    @PostMapping("/breakdown")
    public List<Row> breakdown(@RequestBody Req req) {
        jdbc.update("INSERT INTO export_log (t) VALUES (?)", req.tenant());
        return reportService.breakdown(req);
    }
}
''',
        "src/main/java/com/x/ReportService.java": '''package com.x;

public interface ReportService {
    List<Row> loadReports(String tenant);
    List<Row> breakdown(Req req);
}
''',
        "src/main/java/com/x/ReportServiceImpl.java": '''package com.x;

@Service
public class ReportServiceImpl implements ReportService {
    private final ReportDao dao;
    private final JdbcTemplate jdbc;

    @Override
    public List<Row> loadReports(String tenant) {
        return dao.findReports(tenant);
    }

    @Override
    public List<Row> breakdown(Req req) {
        return jdbc.queryForList("SELECT * FROM export_rows WHERE t = ?", req.tenant());
    }

    @Scheduled(cron = "0 0 * * * *")
    public void refresh() {
        jdbc.update("DELETE FROM report_cache");
    }

    @KafkaListener(topics = "report-events")
    public void onEvent(String payload) {
        jdbc.update("INSERT INTO report_events (p) VALUES (?)", payload);
    }

    @PostConstruct
    void warm() {
        jdbc.queryForList("SELECT * FROM report_warm");
    }
}
''',
        "src/main/java/com/x/ReportDao.java": '''package com.x;

@Repository
public class ReportDao {
    private final JdbcTemplate jdbc;

    public List<Row> findReports(String tenant) {
        return jdbc.queryForList("SELECT * FROM reports WHERE tenant = ?", tenant);
    }

    public List<Row> update(String tenant) {
        return jdbc.queryForList("SELECT * FROM never_called WHERE tenant = ?", tenant);
    }
}
''',
        "src/test/java/com/x/ReportDaoTest.java": '''package com.x;

class ReportDaoTest {
    private ReportDao dao;
    private JdbcTemplate jdbc;

    @Test
    void finds() {
        jdbc.update("INSERT INTO reports (tenant) VALUES ('t')");
        dao.findReports("t");
    }
}
''',
    })
    s = site(inv, "SELECT * FROM reports")
    assert s["origins"] == [{"kind": "http", "name": "GET /reports/query",
                             "file": "src/main/java/com/x/ReportController.java", "line": 9, "hops": 2}]
    assert s["role"] == "app" and s["test_origin_count"] == 1
    assert names(site(inv, "FROM export_rows")) == ["POST /reports/breakdown"]
    assert site(inv, "INTO export_log")["origins"][0]["hops"] == 0
    r = site(inv, "DELETE FROM report_cache")
    assert kinds(r) == {"job"} and r["role"] == "job"
    e = site(inv, "INTO report_events")
    assert kinds(e) == {"consumer"} and e["origins"][0]["name"] == "ReportServiceImpl.onEvent (report-events)"
    w = site(inv, "FROM report_warm")
    assert kinds(w) == {"main"} and w["role"] == "app"
    # jdbc.update(...) is a JdbcTemplate call: it must not resolve to ReportDao.update
    assert site(inv, "FROM never_called")["origins"] == []
    t = site(inv, "INTO reports")
    assert t["is_test"] and t["role"] == "test" and kinds(t) == {"test"}


def test_java_sql_constant_is_traced_to_the_method_that_uses_it(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/com/x/Queries.java": '''package com.x;

public class Queries {
    public static final String TENANT_SUMMARY_SQL =
        "SELECT tenant, count(*) FROM tenant_summary GROUP BY tenant";
}
''',
        "src/main/java/com/x/SummaryController.java": '''package com.x;

@RestController
public class SummaryController {
    private final JdbcTemplate jdbc;

    @GetMapping("/summary")
    public List<Row> summary() {
        return jdbc.queryForList(Queries.TENANT_SUMMARY_SQL);
    }
}
''',
    })
    rows = [c for c in inv["call_sites"] if "tenant_summary" in (c["sql"] or "")]
    assert rows and all(names(c) == ["GET /summary"] for c in rows)


# --------------------------------------------------------------------------- roles, areas, robustness

def test_sql_files_migrations_and_areas(tmp_path):
    files = {
        "migrations/001_init.sql": "CREATE TABLE a (id INT);\nCREATE TABLE b (id INT);\n",
        "tools/report.py": 'def f(c):\n    c.execute("SELECT * FROM tool_rows")\n',
        "legacy_unused/old.py": 'def f(c):\n    c.execute("SELECT * FROM old_rows")\n',
    }
    for i in range(6):
        files[f"app/mod{i}/q.py"] = f'def f{i}(c):\n    c.execute("SELECT * FROM app_rows_{i}")\n'
    inv = run(tmp_path, files)
    assert {c["role"] for c in inv["call_sites"] if c["file"].startswith("migrations/")} == {"migration"}
    assert site(inv, "FROM tool_rows")["role"] == "tooling"
    assert site(inv, "FROM old_rows")["role"] == "script"
    assert site(inv, "FROM app_rows_0")["role"] == "unknown"
    areas = {a["path"]: a for a in inv["areas"]}
    assert set(areas) == {"app", "migrations", "tools", "legacy_unused"}
    assert areas["app"]["sites"] == 6 and len(areas["app"]["sample_files"]) == 5
    assert areas["migrations"]["role"] == "migration" and areas["migrations"]["basis"] == "path"
    assert areas["app"]["description"] == ""
    assert sum(a["sites"] for a in inv["areas"]) == len(inv["call_sites"])


def test_broken_source_does_not_crash_and_every_site_has_the_fields(tmp_path):
    inv = run(tmp_path, {
        "a.py": 'def f(c:\n    c.execute("SELECT * FROM broken_py"\n\n@@@ ???\n',
        "b.rs": 'fn f( { sqlx::query("SELECT * FROM broken_rs") ',
        "c.go": 'package x\nfunc f( {\n db.Query("SELECT * FROM broken_go"\n',
        "D.java": 'class D { void f( { jdbc.query("SELECT * FROM broken_java" } ',
    })
    for c in inv["call_sites"]:
        assert c["role"] in {"app", "job", "script", "migration", "tooling", "test", "unknown"}
        assert c["role_basis"] in {"path", "entry_point"}
        assert isinstance(c["origins"], list) and len(c["origins"]) <= 5
        assert c["origin_count"] >= len(c["origins"])
    assert "entry_points" in inv and "areas" in inv


def test_java_inherited_call_does_not_land_in_a_sibling_class(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/com/x/Base.java": "package com.x;\npublic abstract class Base {\n    abstract Object rows();\n}\n",
        "src/main/java/com/x/A.java": '''package com.x;

@RestController
public class A extends Base {
    private JdbcTemplate jdbc;

    @GetMapping("/a")
    public Object get() { return rows(); }

    Object rows() { return jdbc.queryForList("SELECT * FROM a_rows"); }
}
''',
        "src/main/java/com/x/B.java": '''package com.x;

public class B extends Base {
    private JdbcTemplate jdbc;

    Object rows() { return jdbc.queryForList("SELECT * FROM b_rows"); }
}
''',
    })
    assert names(site(inv, "FROM a_rows")) == ["GET /a"]
    assert site(inv, "FROM b_rows")["origins"] == []


def test_go_value_returned_by_a_library_is_not_resolved_by_method_name(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "diag/diag.go": '''package diag

type Conn struct{}

func (c *Conn) Select(ctx context.Context) {
	db.Query("SELECT * FROM diag_rows")
}
''',
        "wf/wf.go": '''package wf

import "go.temporal.io/sdk/workflow"

func Flow(ctx workflow.Context) error {
	selector := workflow.NewSelector(ctx)
	selector.Select(ctx)
	return nil
}

func register(w worker.Worker) { w.RegisterWorkflow(Flow) }
''',
    })
    assert site(inv, "FROM diag_rows")["origins"] == []
    assert entry(inv, "wf.Flow")["kind"] == "workflow"


def test_only_a_tools_program_reaches_library_code(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "cmd/rollup-dryrun/main.go": '''package main

import "example.com/svc/store"

func main() { store.Recount() }
''',
        "store/store.go": '''package store

func Recount() { db.Query("SELECT count(*) FROM recount_rows") }
''',
    })
    s = site(inv, "FROM recount_rows")
    assert kinds(s) == {"main"} and s["role"] == "script" and s["role_basis"] == "entry_point"
