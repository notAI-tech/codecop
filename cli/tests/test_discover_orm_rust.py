"""Diesel: the table! schema and query DSL chains as SQL. Synthetic fixtures only."""

from __future__ import annotations

from pathlib import Path
from codecop.discover import discover


SCHEMA = '''// @generated automatically by Diesel CLI.
diesel::table! {
    users (id) {
        id -> Int4,
        name -> Text,
        #[sql_name = "email_address"]
        email -> Varchar,
        banned -> Bool,
        created_at -> Timestamptz,
    }
}

diesel::table! {
    posts (id) {
        id -> Int4,
        user_id -> Int4,
        title -> Text,
        score -> Int4,
        deleted -> Bool,
    }
}

diesel::table! {
    post_likes (user_id, post_id) {
        user_id -> Int4,
        post_id -> Int4,
    }
}

diesel::joinable!(posts -> users (user_id));
diesel::joinable!(post_likes -> users (user_id));
diesel::joinable!(post_likes -> posts (post_id));
diesel::allow_tables_to_appear_in_same_query!(users, posts, post_likes);
'''


QUERIES = '''use crate::schema::{post_likes, posts, users};
use diesel::prelude::*;
use diesel::dsl::{count_star, insert_into, not, update};

#[derive(Queryable, Selectable)]
#[diesel(table_name = users)]
pub struct User { pub id: i32, pub name: String }

impl User {
    pub fn read(conn: &mut PgConnection, user_id: i32) -> QueryResult<User> {
        users::table.find(user_id).first(conn)
    }

    pub fn by_email(conn: &mut PgConnection, email: &str) -> QueryResult<Vec<(i32, String)>> {
        users::table
            .filter(users::email.eq(email).and(not(users::banned)))
            .select((users::id, users::name))
            .order(users::created_at.desc())
            .limit(20)
            .load(conn)
    }

    pub fn posts_of(conn: &mut PgConnection, uid: i32) -> QueryResult<Vec<String>> {
        use crate::schema::posts::dsl::{deleted, title};
        posts::table
            .inner_join(users::table)
            .filter(users::id.eq(uid))
            .filter(deleted.eq(false))
            .select(title)
            .load(conn)
    }

    pub fn list(conn: &mut PgConnection, banned: Option<bool>, min_score: i32, limit: i64) -> QueryResult<Vec<User>> {
        let mut query = users::table.select(User::as_select()).into_boxed();
        if let Some(b) = banned {
            query = query.filter(users::banned.eq(b));
        }
        query = query.filter(users::id.eq_any(posts::table.filter(posts::score.gt(min_score)).select(posts::user_id)));
        query.order_by(users::id.asc()).limit(limit).load(conn)
    }

    pub fn count(conn: &mut PgConnection) -> QueryResult<i64> {
        users::table.filter(users::banned.eq(false)).select(count_star()).first(conn)
    }

    pub fn create(conn: &mut PgConnection, name: &str, email: &str) -> QueryResult<User> {
        insert_into(users::table)
            .values((users::name.eq(name), users::email.eq(email)))
            .on_conflict(users::email)
            .do_nothing()
            .get_result(conn)
    }

    pub fn create_form(conn: &mut PgConnection, form: &UserForm) -> QueryResult<usize> {
        diesel::insert_into(users::table).values(form).execute(conn)
    }

    pub fn ban(conn: &mut PgConnection, uid: i32) -> QueryResult<usize> {
        update(users::table.find(uid)).set(users::banned.eq(true)).execute(conn)
    }

    pub fn unlike(conn: &mut PgConnection, uid: i32, pid: i32) -> QueryResult<usize> {
        diesel::delete(post_likes::table.find((uid, pid))).execute(conn)
    }

    pub fn like_all(conn: &mut PgConnection, uid: i32, pids: &[i32]) -> QueryResult<()> {
        for pid in pids {
            insert_into(post_likes::table)
                .values((post_likes::user_id.eq(uid), post_likes::post_id.eq(pid)))
                .execute(conn)?;
        }
        Ok(())
    }

    fn base() -> _ {
        posts::table.inner_join(users::table).filter(posts::deleted.eq(false))
    }

    pub fn top(conn: &mut PgConnection) -> QueryResult<Vec<(i32, String)>> {
        Self::base().select((posts::id, users::name)).order(posts::score.desc()).limit(10).load(conn)
    }

    pub fn likers(conn: &mut PgConnection, min: i32) -> QueryResult<Vec<String>> {
        post_likes::table
            .inner_join(posts::table)
            .inner_join(users::table)
            .filter(posts::score.gt(min))
            .select(users::name)
            .load(conn)
    }

    pub fn authors(conn: &mut PgConnection) -> QueryResult<Vec<String>> {
        post_likes::table.inner_join(posts::table.inner_join(users::table)).select(users::name).load(conn)
    }

    pub fn passed_on(conn: &mut PgConnection) -> QueryResult<usize> {
        let q = posts::table.filter(posts::deleted.eq(false));
        run_elsewhere(q, conn)
    }

    pub fn purge(conn: &mut PgConnection, user: &User) -> QueryResult<usize> {
        let old = posts::table.filter(posts::deleted.eq(true)).select(posts::user_id);
        diesel::delete(users::table.filter(users::id.eq_any(old))).execute(conn)?;
        diesel::delete(user).execute(conn)
    }

    pub fn returned(min: i32) -> posts::BoxedQuery<'static, diesel::pg::Pg> {
        posts::table.filter(posts::score.gt(min)).into_boxed()
    }
}

pub fn not_a_query(users: Vec<String>) -> Option<String> {
    users.first().cloned()
}
'''


def run(tmp_path: Path, **kw) -> dict:
    for rel, text in {"src/schema.rs": SCHEMA, "src/user.rs": QUERIES}.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return discover(tmp_path, **kw)


def lib(inv, name):
    """One library's row of the ORM coverage structure (summary.orm.libraries)."""
    return inv["summary"]["orm"]["libraries"][name]


def why(inv, name):
    return {r["reason"]: r["count"] for r in lib(inv, name)["reasons"]}


def test_table_macro_gives_tables(tmp_path):
    inv = run(tmp_path)
    tables = {t["name"]: t for t in inv["tables"]}
    assert [c["name"] for c in tables["users"]["columns"]] == ["id", "name", "email_address", "banned", "created_at"]
    assert tables["users"]["primary_key"] == "id" and tables["post_likes"]["primary_key"] == "user_id, post_id"
    assert tables["users"]["indexes"] == [{"name": "", "columns": ["id"], "unique": True, "primary": True}]


# ---- from test_discover_ecto_rust_libraries -------------------------------------------------------------------


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _orm(inv: dict, lib: str) -> list[dict]:
    return [s for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == lib and not s["is_test"]]


ECTO = {
    "mix.exs": 'defmodule App.MixProject do\n  defp deps, do: [{:ecto_sql, "~> 3.0"}, {:postgrex, ">= 0.0.0"}]\nend\n',
    "lib/app/repo.ex": "defmodule App.Repo do\n  use Ecto.Repo, otp_app: :app, adapter: Ecto.Adapters.Postgres\nend\n",
    "lib/app/ch_repo.ex": "defmodule App.ClickhouseRepo do\n  use Ecto.Repo, otp_app: :app, adapter: Ecto.Adapters.ClickHouse\nend\n",
    "lib/app/site.ex": '''defmodule App.Site do
  use Ecto.Schema
  import Ecto.Changeset

  schema "sites" do
    field :domain, :string
    field :public, :boolean
    belongs_to :team, App.Team
    has_many :goals, App.Goal
    timestamps()
  end

  def changeset(site, attrs) do
    site |> cast(attrs, [:domain, :public])
  end
end
''',
    "lib/app/goal.ex": '''defmodule App.Goal do
  use Ecto.Schema
  schema "goals" do
    field :event_name, :string
    belongs_to :site, App.Site
  end
end
''',
    "lib/app/sites.ex": '''defmodule App.Sites do
  import Ecto.Query
  alias App.{Repo, Site, ClickhouseRepo}

  def by_domain(domain) do
    from(s in Site, where: s.domain == ^domain, order_by: [desc: s.inserted_at], limit: 1)
    |> Repo.one()
  end

  def public_goals(team_id) do
    q = from s in Site, join: g in assoc(s, :goals), where: s.team_id == ^team_id and s.public, select: g.event_name
    Repo.all(q)
  end

  def create(attrs) do
    %Site{} |> Site.changeset(attrs) |> Repo.insert()
  end

  def visitors(site_id) do
    ClickhouseRepo.one(from e in "events", where: e.site_id == ^site_id, select: count(e.user_id, :distinct))
  end

  def raw(id), do: Repo.query!("SELECT 1 FROM sites WHERE id = $1", [id])
end
''',
    "priv/repo/migrations/20200101_create_sites.exs": '''defmodule App.Repo.Migrations.CreateSites do
  use Ecto.Migration
  def change do
    create table(:sites) do
      add :domain, :string, null: false
      add :public, :boolean
      add :team_id, references(:teams)
      timestamps()
    end
  end
end
''',
}


def test_ecto_calls_become_sql(tmp_path):
    _write(tmp_path, ECTO)
    inv = discover(tmp_path)
    sites = {s["symbol"].split(".")[-1]: s for s in _orm(inv, "ecto")}
    one = sites["by_domain"]
    assert one["sql"].startswith('SELECT s0."id", s0."domain"')
    assert 'FROM "sites" AS s0 WHERE (s0."domain" = «domain») ORDER BY s0."inserted_at" DESC LIMIT 1' in one["sql"]
    assert one["engine"] == "postgres" and one["orm"]["mechanism"] == "orm_api"
    goals = sites["public_goals"]
    assert 'INNER JOIN "goals" AS s1 ON s1."site_id" = s0."id"' in goals["sql"]
    assert goals["sql"].startswith('SELECT s1."event_name"')
    ins = sites["create"]
    assert ins["sql"].startswith('INSERT INTO "sites" ("domain", "public", "inserted_at", "updated_at")')
    ch = sites["visitors"]
    assert ch["engine"] == "clickhouse" and "count(DISTINCT s0.\"user_id\")" in ch["sql"]
    assert sites["raw"]["sql"] == "SELECT 1 FROM sites WHERE id = $1"
    tables = {t["name"]: t for t in inv["tables"]}
    assert {"id", "domain", "team_id", "inserted_at"} <= {c["name"] for c in tables["sites"]["columns"]}


SEA = {
    "Cargo.toml": '[package]\nname = "x"\n[dependencies]\nsea-orm = "1"\n',
    "src/model/users.rs": '''use sea_orm::entity::prelude::*;
#[derive(Clone, Debug, PartialEq, DeriveEntityModel)]
#[sea_orm(table_name = "users")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false)]
    pub user_id: String,
    pub email: String,
    pub display_name: Option<String>,
}
''',
    "src/model/prelude.rs": "pub use super::users::Column as UserColumn;\npub use super::users::Entity as User;\n",
    "src/handler.rs": '''use sea_orm::{EntityTrait, QueryFilter, QueryOrder, ColumnTrait, ActiveModelTrait, Set};
use crate::model::{self, UserColumn};

pub async fn find(db: &DatabaseConnection, email: &str) -> Vec<model::users::Model> {
    model::User::find()
        .filter(UserColumn::Email.eq(email))
        .order_by_asc(UserColumn::DisplayName)
        .all(db)
        .await
        .unwrap()
}

pub async fn create(db: &DatabaseConnection, id: String) {
    let new_user = model::users::ActiveModel {
        user_id: Set(id),
        email: Set("a@b".to_owned()),
        ..Default::default()
    };
    new_user.insert(db).await.unwrap();
}
''',
}


def test_sea_orm_calls_become_sql(tmp_path):
    _write(tmp_path, SEA)
    inv = discover(tmp_path)
    sites = {s["symbol"].split("::")[-1]: s for s in _orm(inv, "sea-orm")}
    assert sites["find"]["sql"] == ('SELECT "users"."user_id", "users"."email", "users"."display_name" FROM "users" '
                                    'WHERE "users"."email" = «email» ORDER BY "users"."display_name" ASC')
    assert sites["create"]["sql"] == 'INSERT INTO "users" ("user_id", "email") VALUES («user_id», «email»)'
    assert any(t["name"] == "users" for t in inv["tables"])


DIESEL = {
    "Cargo.toml": '[package]\nname = "x"\n[dependencies]\ndiesel = "2"\n',
    "src/schema.rs": '''diesel::table! {
    users (id) {
        id -> Int4,
        name -> Text,
    }
}
diesel::table! {
    emails (id) {
        id -> Int4,
        user_id -> Int4,
        email -> Text,
    }
}
diesel::joinable!(emails -> users (user_id));
''',
    "src/models.rs": '''use diesel::prelude::*;
use crate::schema::*;
#[derive(Queryable, Selectable, HasQuery)]
#[diesel(table_name = users)]
pub struct User { pub id: i32, pub name: String }

#[derive(Queryable, Associations)]
#[diesel(table_name = emails)]
#[diesel(belongs_to(User))]
pub struct Email { pub id: i32, pub user_id: i32, pub email: String }

impl User {
    pub fn email(&self, conn: &mut PgConnection) -> QueryResult<String> {
        Email::belonging_to(self).select(emails::email).first(conn)
    }
    pub fn named(conn: &mut PgConnection, n: &str) -> QueryResult<User> {
        User::query().filter(users::name.eq(n)).first(conn)
    }
}
''',
}


def test_diesel_belonging_to_and_has_query(tmp_path):
    _write(tmp_path, DIESEL)
    inv = discover(tmp_path)
    by = {s["symbol"].split("::")[-1]: s for s in _orm(inv, "diesel")}
    assert "FROM emails" in by["email"]["sql"] and "emails.user_id = «self.id»" in by["email"]["sql"]
    assert "FROM users" in by["named"]["sql"] and "users.name = " in by["named"]["sql"]
