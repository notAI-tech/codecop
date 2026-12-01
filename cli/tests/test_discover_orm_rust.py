"""Diesel: the table! schema and query DSL chains as SQL. Synthetic fixtures only."""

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


def test_diesel_chains_become_sql(tmp_path):
    inv = run(tmp_path, default_engine="postgres")
    sites = [c for c in inv["call_sites"] if c.get("orm")]
    by = {c["symbol"].split("::")[-1]: c for c in sites}
    for c in sites:
        assert c["resolution"] == "orm" and c["orm"]["library"] == "diesel" and c["parse_ok"], c["sql"]
        assert c["engine"] == "postgres" and c["language"] == "rust"

    assert by["read"]["sql"] == "SELECT users.id, users.name, users.email_address, users.banned, users.created_at FROM users WHERE users.id = ? LIMIT 1"
    assert by["by_email"]["sql"] == ("SELECT users.id, users.name FROM users WHERE (users.email_address = ? AND NOT (users.banned)) "
                                     "ORDER BY users.created_at DESC LIMIT 20")
    assert by["by_email"]["orm"] == {"library": "diesel", "model_or_table": "users", "operation": "select", "confidence": "high"}
    # joinable! gives the join key; a column imported inside the function resolves to its table
    assert by["posts_of"]["sql"] == ("SELECT posts.title FROM posts INNER JOIN users ON posts.user_id = users.id "
                                     "WHERE users.id = ? AND posts.deleted = FALSE")
    assert by["posts_of"]["tables"] == ["posts", "users"]
    # a boxed query extended later: the conditional filter is a run-time part, the rest is the statement
    assert by["list"]["sql"] == ("SELECT users.id, users.name, users.email_address, users.banned, users.created_at FROM users "
                                 "WHERE «filter(users::banned.eq(b))» AND users.id IN (SELECT posts.user_id FROM posts WHERE posts.score > ?) "
                                 "ORDER BY users.id ASC LIMIT ?")
    assert by["list"]["orm"]["confidence"] == "medium"
    assert by["count"]["sql"] == "SELECT COUNT(*) FROM users WHERE users.banned = FALSE LIMIT 1"
    assert by["create"]["sql"].startswith("INSERT INTO users (name, email_address) VALUES (?, ?) ON CONFLICT (email_address) DO NOTHING RETURNING users.id")
    assert by["create_form"]["sql"] == "INSERT INTO users («form columns») VALUES («form»)"
    assert by["ban"]["sql"] == "UPDATE users SET banned = TRUE WHERE users.id = ?"
    assert by["unlike"]["sql"] == "DELETE FROM post_likes WHERE post_likes.user_id = ? AND post_likes.post_id = ?"
    assert by["like_all"]["in_loop"] and by["like_all"]["statement"] == "insert"
    # the start of the query comes from a helper function
    assert by["top"]["sql"] == ("SELECT posts.id, users.name FROM posts INNER JOIN users ON posts.user_id = users.id "
                                "WHERE posts.deleted = FALSE ORDER BY posts.score DESC LIMIT 10")
    assert "not_a_query" not in by and "returned" not in by and "base" not in by
    # a join is made against the first table of the chain, a nested join against its own parent
    assert by["likers"]["sql"] == ("SELECT users.name FROM post_likes INNER JOIN posts ON post_likes.post_id = posts.id "
                                   "INNER JOIN users ON post_likes.user_id = users.id WHERE posts.score > ?")
    assert by["authors"]["sql"] == ("SELECT users.name FROM post_likes INNER JOIN posts ON post_likes.post_id = posts.id "
                                    "INNER JOIN users ON posts.user_id = users.id")

    cov = lib(inv, "diesel")
    # a subquery kept in a variable belongs to the statement that uses it; delete(&model) is the row with its key
    purge = sorted(c["sql"] for c in sites if c["symbol"].endswith("purge"))
    assert purge == ["DELETE FROM users WHERE users.id = ?",
                     "DELETE FROM users WHERE users.id IN (SELECT posts.user_id FROM posts WHERE posts.deleted = TRUE)"]
    assert cov["translated"] == len(sites) == 15
    # a query handed to another function is counted, with the reason; a helper that returns one is counted at its callers
    assert why(inv, "diesel") == {"query built here and executed elsewhere (returned or passed on)": 1}
    assert cov["reasons"][0]["example"].startswith("src/user.rs:")
    assert inv["summary"]["orm_calls"]["diesel"] == 16


def test_ids_do_not_depend_on_the_formatting_of_the_call(tmp_path):
    a = run(tmp_path / "a")
    global QUERIES
    saved = QUERIES
    try:
        QUERIES = saved.replace("""        users::table
            .filter(users::email.eq(email).and(not(users::banned)))
            .select((users::id, users::name))""", """        users::table.filter(
                users::email.eq(email).and(not(users::banned)),
            ).select((users::id, users::name))""")
        assert QUERIES != saved
        b = run(tmp_path / "b")
    finally:
        QUERIES = saved
    ids = lambda inv: sorted(c["id"] for c in inv["call_sites"] if c.get("orm"))   # noqa: E731
    assert ids(a) == ids(b)
