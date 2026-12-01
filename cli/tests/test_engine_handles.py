"""Which engine a Go call's statement goes to, from where its handle comes from (discover/engine_go.py).

The case: a Go + SQLite + PostgreSQL workspace, an in-process SQLite store package in one module of a
go.work workspace, used through its type from packages of other modules, beside packages that talk to PostgreSQL."""

from pathlib import Path

from codecop import engines
from codecop.discover import discover
from codecop.discover.engine_go import qmark_binds

BT = "`"


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path)


def at(inv: dict, file: str, needle: str) -> dict:
    hits = [s for s in inv["call_sites"] if s["file"] == file and needle in (s["sql"] or "")]
    assert len(hits) == 1, [(s["file"], s["sql"]) for s in inv["call_sites"] if s["file"] == file]
    return hits[0]


WORKSPACE = {
    "go.work": "go 1.22\n\nuse (\n\t./common\n\t./svc\n\t./backend\n)\n",
    "common/go.mod": "module common\n\ngo 1.22\n",
    "svc/go.mod": "module svc\n\ngo 1.22\n\nrequire common v0.0.0\nreplace common => ../common\n",
    "backend/go.mod": "module backend\n\ngo 1.22\n",
    # the SQLite store: opens the driver and nothing else
    "common/sqlstore/db.go": '''package sqlstore

import (
	"database/sql"

	_ "github.com/mattn/go-sqlite3"
)

type DB struct {
	*sql.DB
}

func Open(path string) (*DB, error) {
	db, err := sql.Open("sqlite3", path)
	return &DB{db}, err
}
''',
    # its users, in another module: the handle's type says SQLite
    "common/graph/resolver.go": '''package graph

import "common/sqlstore"

func Resolve(db *sqlstore.DB, repoID int64) error {
	_, err := db.Query(~SELECT id, name FROM nodes WHERE project_id = ? AND kind = 'function'~, repoID)
	return err
}
''',
    # a *sql.DB parameter in the same package: the package speaks through the store type it uses
    "common/graph/diff.go": '''package graph

import "database/sql"

func loadEdges(db *sql.DB) error {
	_, err := db.Query(~SELECT target FROM edges WHERE project_id = ?~, 1)
	return err
}
''',
    # a package that reads SQLite and writes PostgreSQL: each call by what its callers pass
    "common/persist/reader.go": '''package persist

import (
	"context"
	"database/sql"
)

func readFiles(ctx context.Context, db *sql.DB, repoID int64) error {
	_, err := db.QueryContext(ctx, ~SELECT path FROM files WHERE repo_id = $1~, repoID)
	return err
}
''',
    "common/persist/sync.go": '''package persist

import (
	"context"
	"database/sql"

	_ "github.com/lib/pq"
)

func Sync(ctx context.Context, sqliteDB *sql.DB, url string) error {
	pgDB, err := sql.Open("postgres", url)
	if err != nil {
		return err
	}
	if err := readFiles(ctx, sqliteDB, 1); err != nil {
		return err
	}
	_, err = pgDB.ExecContext(ctx, ~INSERT INTO documents (path) VALUES ($1)~, "x")
	return err
}
''',
    # a store reached through a method of a SQLite package's type
    "svc/internal/store/store.go": '''package store

import (
	"database/sql"

	_ "github.com/mattn/go-sqlite3"
)

type Store struct{ db *sql.DB }

func (s *Store) DB() *sql.DB { return s.db }
''',
    "svc/internal/fetcher/fetcher.go": '''package fetcher

import "svc/internal/store"

type Fetcher struct{ store *store.Store }

func (c *Fetcher) Paths(method string) error {
	_, err := c.store.DB().Query(~SELECT url FROM pages WHERE method = ?~, method)
	return err
}
''',
    # the PostgreSQL side of the project
    "backend/internal/handlers/dashboard.go": '''package handlers

import (
	"context"
	"database/sql"

	_ "github.com/jackc/pgx/v5/stdlib"
)

type H struct{ db *sql.DB }

func (h *H) Stats(ctx context.Context, org string) error {
	_, err := h.db.QueryContext(ctx, ~SELECT COALESCE(SUM(item_count),0) FROM orders WHERE tenant_id = $1~, org)
	return err
}
''',
    "backend/go.sum": "",
    "backend/internal/database/database.go": '''package database

import (
	"database/sql"

	_ "github.com/lib/pq"
)

func Open(url string) (*sql.DB, error) { return sql.Open("postgres", url) }
''',
}


def test_the_handle_decides_the_engine_across_modules(tmp_path):
    inv = run(tmp_path, WORKSPACE)
    s = at(inv, "common/graph/resolver.go", "FROM nodes")
    assert (s["engine"], s["engine_basis"]) == ("sqlite", "handle"), s
    assert "sqlstore" in s["engine_detail"] and "sqlite" in s["engine_detail"]
    # a *sql.DB parameter of a package whose only database is the SQLite store it imports
    d = at(inv, "common/graph/diff.go", "FROM edges")
    assert d["engine"] == "sqlite", d
    # the reader's handle is what its caller passes (`sqliteDB`), although the package also opens PostgreSQL
    r = at(inv, "common/persist/reader.go", "FROM files")
    assert (r["engine"], r["engine_basis"]) == ("sqlite", "handle") and "sqliteDB" in r["engine_detail"], r
    w = at(inv, "common/persist/sync.go", "INSERT INTO documents")
    assert w["engine"] == "postgres", w
    c = at(inv, "svc/internal/fetcher/fetcher.go", "FROM pages")
    assert (c["engine"], c["engine_basis"]) == ("sqlite", "handle") and "store" in c["engine_detail"], c
    h = at(inv, "backend/internal/handlers/dashboard.go", "FROM orders")
    assert h["engine"] == "postgres", h
    # the project's choice (postgres, the only server engine) is never given to a SQLite store's statement
    assert not any(s["engine_basis"] == "project_choice" and s["file"].startswith(("common/", "svc/")) for s in inv["call_sites"])


def test_question_mark_placeholders_are_never_postgres_on_the_projects_word(tmp_path):
    files = {
        "go.mod": "module app\n\ngo 1.22\n",
        "main.go": '''package main

import (
	"database/sql"

	_ "github.com/lib/pq"
	_ "github.com/mattn/go-sqlite3"
)

func open() { sql.Open("postgres", "x") }
''',
        # no driver of its own, no store type: only the project's choice would label it
        "jobs/cleanup.go": '''package jobs

import "database/sql"

func Cleanup(db *sql.DB, id int) error {
	_, err := db.Query(~SELECT id FROM tasks WHERE owner = ? AND done = 0~, id)
	return err
}

func Count(db *sql.DB, id int) error {
	_, err := db.Query(~SELECT count(*) FROM tasks WHERE owner = $1~, id)
	return err
}
''',
    }
    inv = run(tmp_path, files)
    q = at(inv, "jobs/cleanup.go", "owner = ?")
    assert q["engine"] != "postgres" and q.get("binds") == "qmark", q
    d = at(inv, "jobs/cleanup.go", "owner = $1")
    assert d["engine"] == "postgres", d
    # rank does not send a `?` statement to a PostgreSQL agent when its label rests on the project's word
    assert engines.get("postgres").site_skip_reason({**q, "engine": "postgres", "engine_basis": "project_choice"}) == "other_engine"
    assert engines.get("postgres").site_skip_reason({**d, "engine_basis": "project_choice"}) == ""


def test_qmark_detection():
    assert qmark_binds("SELECT a FROM t WHERE x = ? AND y IN (?, ?)")
    assert qmark_binds("UPDATE t SET a = ? WHERE id = ?")
    assert not qmark_binds("SELECT a FROM t WHERE x = $1")
    assert not qmark_binds("SELECT data ? 'key' FROM t")                 # PostgreSQL's jsonb operator
    assert not qmark_binds("SELECT a FROM t WHERE note = 'what?'")
    assert not qmark_binds("SELECT a FROM t WHERE x = ? AND y = $2")     # both: not decided by binds


def test_a_package_of_two_engines_keeps_the_projects_choice_only_when_it_is_one_of_them(tmp_path):
    files = {
        "go.mod": "module app\n\ngo 1.22\n",
        "db/open.go": '''package db

import (
	"database/sql"

	_ "github.com/lib/pq"
	_ "github.com/mattn/go-sqlite3"
)

type DB struct{ db *sql.DB }

func Open(kind string) (*sql.DB, error) { return sql.Open(kind, "x") }
''',
        "db/users.go": '''package db

func (d *DB) Users() error {
	_, err := d.db.Query("SELECT id, email FROM users")
	return err
}
''',
    }
    inv = run(tmp_path, files)
    u = at(inv, "db/users.go", "FROM users")
    # the package opens both: the statement runs on either, and the project's choice (postgres) stands
    assert u["engine"] == "postgres" and u.get("engine_candidates") == ["postgres", "sqlite"], u
