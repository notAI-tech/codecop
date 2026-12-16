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


# --------------------------------------------------------------------------- Go

GO_MOD = "module example.com/svc\n\ngo 1.22\n"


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


# --------------------------------------------------------------------------- roles, areas, robustness




def test_benchmark_and_example_callers_do_not_hide_library_queries(tmp_path):
    inv = run(tmp_path, {
        "store/read.py": '''
def fetch():
    return conn.execute("SELECT id FROM records")
''',
        "store/write.py": '''
def save():
    conn.execute("INSERT INTO events VALUES (?)", (1,))
''',
        "benchmark/run.py": '''
from store.read import fetch
if __name__ == "__main__":
    fetch()
    conn.execute("SELECT elapsed FROM timings")
''',
        "examples/run.py": '''
from store.read import fetch
if __name__ == "__main__":
    fetch()
    conn.execute("SELECT id FROM demos")
''',
    })
    read = site(inv, "records")
    assert {o["file"] for o in read["origins"]} == {"benchmark/run.py", "examples/run.py"}
    assert read["role"] == site(inv, "events")["role"] == "unknown"
    assert site(inv, "timings")["role"] == "tooling"
    assert site(inv, "demos")["role"] == "script"
