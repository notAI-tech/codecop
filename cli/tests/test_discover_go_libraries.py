"""Go ORM and builder libraries: bun chains translated to SQL; ent client calls outside the generated package."""

from __future__ import annotations

from pathlib import Path

from codecop.discover import discover

GOMOD = "module example.com/app\n\ngo 1.22\n\nrequire github.com/uptrace/bun v1.2.0\n"

BUN_MODELS = '''package store

import (
	"time"

	"github.com/uptrace/bun"
)

type User struct {
	bun.BaseModel `bun:"table:users,alias:u"`

	ID        int64     `bun:"id,pk,autoincrement"`
	OrgID     string    `bun:"org_id,notnull"`
	Email     string    `bun:"email"`
	CreatedAt time.Time `bun:"created_at"`
	Profile   *Profile  `bun:"rel:belongs-to,join:profile_id=id"`
	ProfileID int64     `bun:"profile_id"`
	Posts     []*Post   `bun:"rel:has-many,join:id=author_id"`
}

type Profile struct {
	bun.BaseModel `bun:"profiles,alias:p"`

	ID   int64  `bun:",pk"`
	Lang string `bun:"lang"`
}

type Post struct {
	ID        int64     `bun:",pk,autoincrement"`
	AuthorID  int64     `bun:"author_id"`
	Title     string
	DeletedAt time.Time `bun:",soft_delete,nullzero"`
}
'''

BUN_STORE = '''package store

import (
	"context"

	"github.com/uptrace/bun"
)

type Store struct {
	db *bun.DB
}

func (s *Store) ByOrg(ctx context.Context, orgID string, search string) ([]*User, error) {
	var users []*User
	q := s.db.NewSelect().
		Model(&users).
		Where("org_id = ?", orgID).
		Order("created_at DESC").
		Limit(20)
	if search != "" {
		q = q.Where("email LIKE ?", "%"+search+"%")
	}
	err := q.Scan(ctx)
	return users, err
}

func (s *Store) One(ctx context.Context, id int64) (*User, error) {
	u := new(User)
	err := s.db.NewSelect().Model(u).Relation("Profile").Where("? = ?", bun.Ident("u.id"), id).Scan(ctx)
	return u, err
}

func (s *Store) Count(ctx context.Context) (int, error) {
	return s.db.NewSelect().Model((*Post)(nil)).Where("author_id = ?", 1).Count(ctx)
}

func (s *Store) Create(ctx context.Context, u *User) error {
	_, err := s.db.NewInsert().Model(u).On("CONFLICT (id) DO UPDATE").Set("email = EXCLUDED.email").Exec(ctx)
	return err
}

func (s *Store) Rename(ctx context.Context, u *User) error {
	_, err := s.db.NewUpdate().Model(u).Column("email").WherePK().Exec(ctx)
	return err
}

func (s *Store) Drop(ctx context.Context, id int64) error {
	_, err := s.db.NewDelete().Model((*Post)(nil)).Where("id = ?", id).Exec(ctx)
	return err
}

func (s *Store) Migrate(ctx context.Context) error {
	_, err := s.db.NewCreateTable().Model((*Profile)(nil)).IfNotExists().Exec(ctx)
	return err
}
'''


def _write(root: Path, files: dict[str, str]) -> None:
	for rel, text in files.items():
		p = root / rel
		p.parent.mkdir(parents=True, exist_ok=True)
		p.write_text(text)


def _bun_sites(inv: dict) -> list[dict]:
	return [s for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == "bun"]


def test_bun_chains_become_statements(tmp_path: Path) -> None:
	_write(tmp_path, {"go.mod": GOMOD, "store/models.go": BUN_MODELS, "store/store.go": BUN_STORE})
	inv = discover(tmp_path)
	sites = _bun_sites(inv)
	by_symbol: dict[str, list[str]] = {}
	for s in sites:
		by_symbol.setdefault(s["symbol"].split(".")[-1], []).append(s["sql"])
		assert s["orm"]["mechanism"] == "query_builder"
	sel = by_symbol["ByOrg"][0]
	assert sel.startswith('SELECT u.id, u.org_id, u.email, u.created_at, u.profile_id FROM users AS u WHERE org_id = ?')
	assert "ORDER BY created_at DESC LIMIT 20" in sel
	assert "«" in sel and "email LIKE ?" in sel          # the conditional filter stays a run-time part
	one = by_symbol["One"]
	assert any("LEFT JOIN profiles AS profile ON profile.id = u.profile_id" in x and "u.id = ?" in x for x in one)
	assert by_symbol["Count"] == ["SELECT count(*) FROM posts AS post WHERE author_id = ? AND post.deleted_at IS NULL"]
	ins = by_symbol["Create"][0]
	assert ins.startswith("INSERT INTO users (org_id, email, created_at, profile_id) VALUES (?, ?, ?, ?)")
	assert "ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email" in ins
	assert by_symbol["Rename"] == ["UPDATE users AS u SET email = ? WHERE id = ?"]
	# a soft-delete model: bun's Delete is an UPDATE of the soft_delete column
	assert by_symbol["Drop"][0].startswith("UPDATE posts AS post SET deleted_at = ? WHERE")
	assert by_symbol["Migrate"][0].startswith("CREATE TABLE IF NOT EXISTS profiles (id bigint PRIMARY KEY, lang varchar)")
	names = {t["name"] for t in inv["tables"]}
	assert {"users", "profiles", "posts"} <= names


ENT_WRITES = '''package store

import (
	"context"

	"example.com/app/ent"
	"example.com/app/ent/task"
	"example.com/app/ent/job"
)

type Store struct{ client *ent.Client }

func (s *Store) Add(ctx context.Context, org string) (*ent.Job, error) {
	return s.client.Job.Create().SetAccountID(org).SetStatus("queued").Save(ctx)
}

func (s *Store) Finish(ctx context.Context, id int, failed bool) error {
	upd := s.client.Job.UpdateOneID(id)
	upd.SetStatus("done")
	if failed {
		upd.ClearDeletedAt()
	}
	_, err := upd.Save(ctx)
	return err
}

func (s *Store) Archive(ctx context.Context, org string) (int, error) {
	return s.client.Job.Update().Where(job.AccountIDEQ(org), job.DeletedAtIsNil()).SetStatus("archived").Save(ctx)
}

func (s *Store) Purge(ctx context.Context, jobID int) (int, error) {
	return s.client.Task.Delete().Where(task.JobIDEQ(jobID)).Exec(ctx)
}
'''


def test_ent_writes_outside_the_generated_package(tmp_path: Path) -> None:
	from test_discover_ent import ENT_CLIENT, ENT_TASK, ENT_JOB
	_write(tmp_path, {"go.mod": "module example.com/app\n\nrequire entgo.io/ent v0.14.1\n", "ent/client.go": ENT_CLIENT,
					  "ent/job/job.go": ENT_JOB, "ent/task/task.go": ENT_TASK, "store/store.go": ENT_WRITES})
	inv = discover(tmp_path)
	got = {s["symbol"].split(".")[-1]: s["sql"] for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == "ent"}
	assert got["Add"] == 'INSERT INTO "jobs" ("account_id", "status") VALUES ($1, $2) RETURNING "id"'
	assert got["Finish"].startswith('UPDATE "jobs" SET "status" = $1, "deleted_at" = $2 /* optional */ WHERE "jobs"."id" = $3')
	assert got["Archive"] == ('UPDATE "jobs" SET "status" = $2 WHERE "jobs"."account_id" = $1 AND "jobs"."deleted_at" IS NULL')
	assert got["Purge"] == 'DELETE FROM "tasks" WHERE "tasks"."job_id" = $1'
