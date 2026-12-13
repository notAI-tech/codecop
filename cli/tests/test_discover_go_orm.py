"""Go ORMs, query builders and named queries: xorm, GORM, squirrel, go-sqlbuilder, sqlc, goyesql.

Every fixture is synthetic: small files written for these tests, in the shapes real projects use."""

from __future__ import annotations

from pathlib import Path
from codecop.discover import discover


BT = "`"


GO_MOD = "module example.com/app\n\ngo 1.22\n"


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    files = {"go.mod": GO_MOD, **files}
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path, **kw)


def lib(inv, name):
    """One library's row of the ORM coverage structure (summary.orm.libraries)."""
    return inv["summary"]["orm"]["libraries"][name]


def why(inv, name):
    return {r["reason"]: r["count"] for r in lib(inv, name)["reasons"]}


def orm(inv: dict, symbol: str | None = None, **where) -> list[dict]:
    out = [c for c in inv["call_sites"] if c.get("orm") and all(c[k] == v for k, v in where.items())]
    return [c for c in out if symbol is None or c["symbol"] == symbol]


def one(inv: dict, symbol: str) -> dict:
    found = orm(inv, symbol)
    assert len(found) == 1, [(c["line"], c["sql"]) for c in found]
    return found[0]


XORM_DB = '''package db

import (
	"context"

	"xorm.io/builder"
	"xorm.io/xorm"
	"xorm.io/xorm/names"
)

// The project's own name for a session: an interface whose methods return *xorm.Session.
type Engine interface {
	Where(any, ...any) *xorm.Session
	Table(any) *xorm.Session
	ID(any) *xorm.Session
	Find(any, ...any) error
	Get(...any) (bool, error)
	Insert(...any) (int64, error)
	Delete(...any) (int64, error)
}

var x *xorm.Engine

func init() { x.SetMapper(names.GonicMapper{}) }

func GetEngine(ctx context.Context) Engine { return x.Context(ctx) }

type FindOptions interface {
	ToConds() builder.Cond
	ToOrders() string
}

func Find[T any](ctx context.Context, opts FindOptions) ([]*T, error) {
	sess := GetEngine(ctx).Where(opts.ToConds())
	sess.OrderBy(opts.ToOrders())
	objects := make([]*T, 0, 10)
	if err := sess.Find(&objects); err != nil {
		return nil, err
	}
	return objects, nil
}

func GetByID[T any](ctx context.Context, id int64) (*T, bool, error) {
	var bean T
	has, err := GetEngine(ctx).ID(id).NoAutoCondition().Get(&bean)
	return &bean, has, err
}

func Insert(ctx context.Context, beans ...any) error {
	_, err := GetEngine(ctx).Insert(beans...)
	return err
}

func DeleteByBean(ctx context.Context, bean any) (int64, error) {
	return GetEngine(ctx).Delete(bean)
}

func Exist[T any](ctx context.Context, cond builder.Cond) (bool, error) {
	var bean T
	return GetEngine(ctx).Where(cond).NoAutoCondition().Exist(&bean)
}
'''


XORM_MODELS = '''package issues

import (
	"context"

	"example.com/app/models/db"
	"xorm.io/builder"
)

type Issue struct {
	ID       int64 ~xorm:"pk autoincr"~
	RepoID   int64 ~xorm:"INDEX UNIQUE(repo_index)"~
	Index    int64 ~xorm:"UNIQUE(repo_index)"~
	PosterID int64 ~xorm:"INDEX"~
	Poster   *User ~xorm:"-"~
	Title    string
	IsClosed bool
	IsPull   bool
	Created  int64 ~xorm:"'created_unix' created"~
	Updated  int64 ~xorm:"'updated_unix' updated"~
}

type User struct {
	ID   int64 ~xorm:"pk autoincr"~
	Name string
}

func (u *User) TableName() string { return "user" }

type IssueList []*Issue

type FindIssuesOptions struct {
	RepoID   int64
	PosterID int64
}

func (opts FindIssuesOptions) ToConds() builder.Cond {
	cond := builder.NewCond()
	cond = cond.And(builder.Eq{"is_pull": false})
	if opts.RepoID != 0 {
		cond = cond.And(builder.Eq{"repo_id": opts.RepoID})
	}
	if opts.PosterID != 0 {
		cond = cond.And(builder.In("poster_id", builder.Select("id").From("member").Where(builder.Eq{"org_id": opts.PosterID})))
	}
	return cond
}

func (opts FindIssuesOptions) ToOrders() string { return "id DESC" }

func GetIssueByIndex(ctx context.Context, repoID, index int64) (*Issue, error) {
	issue := &Issue{RepoID: repoID, Index: index}
	_, err := db.GetEngine(ctx).Get(issue)
	return issue, err
}

func (issue *Issue) LoadPoster(ctx context.Context) error {
	if issue.Poster == nil {
		u, _, err := db.GetByID[User](ctx, issue.PosterID)
		issue.Poster = u
		return err
	}
	return nil
}

func (issue *Issue) LoadAttributes(ctx context.Context) error {
	return issue.LoadPoster(ctx)
}

func CountIssues(ctx context.Context, repoID int64, closed bool) (int64, error) {
	sess := db.GetEngine(ctx).Where("repo_id = ?", repoID)
	if closed {
		sess.And("is_closed = ?", true)
	}
	return sess.Count(new(Issue))
}

func Issues(ctx context.Context, opts *FindIssuesOptions) (IssueList, error) {
	sess := db.GetEngine(ctx).
		Join("INNER", "repository", "issue.repo_id = repository.id").
		Where(opts.ToConds()).
		OrderBy("issue.id DESC").
		Limit(20, 40)
	issues := make(IssueList, 0, 20)
	return issues, sess.Find(&issues)
}

func CloseIssue(ctx context.Context, issue *Issue) error {
	_, err := db.GetEngine(ctx).ID(issue.ID).Cols("is_closed").Update(issue)
	return err
}

func NewIssue(ctx context.Context, issue *Issue) error {
	return db.Insert(ctx, issue)
}

func DeleteIssue(ctx context.Context, id int64) error {
	_, err := db.DeleteByBean(ctx, &Issue{ID: id})
	return err
}

func IDs(ctx context.Context, repoID int64) ([]int64, error) {
	ids := make([]int64, 0, 10)
	return ids, db.GetEngine(ctx).Table("issue").Cols("id").Where("repo_id = ?", repoID).Find(&ids)
}

func Dynamic(ctx context.Context, table string) error {
	var rows []map[string]any
	return db.GetEngine(ctx).Table(table).Find(&rows)
}
'''


XORM_ROUTER = '''package routers

import (
	"context"
	"net/http"

	"example.com/app/models/db"
	"example.com/app/models/issues"
	"xorm.io/builder"
)

func ListIssues(w http.ResponseWriter, r *http.Request) {
	ctx := context.Background()
	list, _ := db.Find[issues.Issue](ctx, issues.FindIssuesOptions{RepoID: 1})
	for _, issue := range list {
		if err := issue.LoadAttributes(ctx); err != nil {
			return
		}
	}
	ok, _ := db.Exist[issues.Issue](ctx, builder.Eq{"repo_id": 1, "poster_id": 2})
	_ = ok
}
'''


MAIN = '''package main

import (
	"net/http"

	"example.com/app/routers"
)

func main() {
	http.HandleFunc("/issues", routers.ListIssues)
	http.ListenAndServe(":8080", nil)
}
'''


def xorm_inventory(tmp_path):
    return run(tmp_path, {"models/db/db.go": XORM_DB, "models/issues/issue.go": XORM_MODELS, "routers/list.go": XORM_ROUTER,
                          "main.go": MAIN})


def test_xorm_join_selects_star_and_resolves_the_options_conditions(tmp_path):
    inv = xorm_inventory(tmp_path)
    issues = one(inv, "Issues")
    assert issues["sql"] == ("SELECT * FROM issue INNER JOIN repository ON issue.repo_id = repository.id WHERE is_pull = ? AND («repo_id = ?») "
                             "AND («poster_id IN (SELECT id FROM member WHERE org_id = ?)») ORDER BY issue.id DESC LIMIT 20 OFFSET 40")
    assert issues["tables"] == ["issue", "repository"]      # a table named only inside a run-time part is not listed
    assert "select_star" in issues["flags"]


GORM = '''package store

import (
	"context"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

type Account struct {
	ID        string    ~gorm:"primaryKey"~
	Domain    string    ~gorm:"index"~
	Peers     []Peer    ~gorm:"foreignKey:AccountID;references:id"~
	Settings  *Settings ~gorm:"embedded;embeddedPrefix:settings_"~
	DeletedAt gorm.DeletedAt
}

type Settings struct {
	PeerLoginExpiration int64
}

type Peer struct {
	ID        string ~gorm:"primaryKey"~
	AccountID string ~gorm:"index"~
	Key       string ~gorm:"column:pub_key;uniqueIndex"~
	DNSLabel  string
}

type PolicyRule struct {
	ID       uint
	PolicyID string
}

const accountIDCondition = "account_id = ?"

type SqlStore struct {
	db *gorm.DB
}

func (s *SqlStore) GetAccount(ctx context.Context, id string) (*Account, error) {
	var account Account
	result := s.db.WithContext(ctx).Preload(clause.Associations).First(&account, "id = ?", id)
	return &account, result.Error
}

func (s *SqlStore) GetAccountPeers(ctx context.Context, lock string, accountID string) ([]*Peer, error) {
	tx := s.db
	if lock != "" {
		tx = tx.Clauses(clause.Locking{Strength: lock})
	}
	var peers []*Peer
	result := tx.Find(&peers, accountIDCondition, accountID)
	return peers, result.Error
}

func (s *SqlStore) CountPeers(ctx context.Context, accountID string) (int64, error) {
	var n int64
	err := s.db.Model(&Peer{}).Where("account_id = ? AND dns_label <> ?", accountID, "").Count(&n).Error
	return n, err
}

func (s *SqlStore) SavePeer(ctx context.Context, peer *Peer) error { return s.db.Save(peer).Error }

func (s *SqlStore) CreatePeer(ctx context.Context, peer *Peer) error { return s.db.Create(peer).Error }

func (s *SqlStore) DeleteRules(ctx context.Context, policyID string) error {
	return s.db.Delete(&PolicyRule{}, "policy_id = ?", policyID).Error
}

func (s *SqlStore) Touch(ctx context.Context, id string) error {
	return s.db.Model(&Peer{}).Where("id = ?", id).Update("dns_label", "x").Error
}

func (s *SqlStore) DeleteAccount(ctx context.Context, a *Account) error {
	return s.db.Transaction(func(tx *gorm.DB) error {
		if err := tx.Where(&Peer{AccountID: a.ID}).Delete(&Peer{}).Error; err != nil {
			return err
		}
		return tx.Delete(a).Error
	})
}

func (s *SqlStore) Domains(ctx context.Context) ([]string, error) {
	var out []string
	err := s.db.Table("accounts").Select("domain").Where("domain <> ''").Order("domain").Limit(10).Pluck("domain", &out).Error
	return out, err
}

func (s *SqlStore) Raw(ctx context.Context) error {
	return s.db.Exec("UPDATE peers SET dns_label = '' WHERE account_id IS NULL").Error
}
'''


def test_gorm_preload_is_one_site_per_statement(tmp_path):
    inv = run(tmp_path, {"store/gorm.go": GORM})
    main, peers = orm(inv, "(*SqlStore).GetAccount")
    assert main["line"] == peers["line"] == 42
    assert main["sql"] == ("SELECT id, domain, settings_peer_login_expiration, deleted_at FROM accounts WHERE id = ? "
                           "AND accounts.deleted_at IS NULL ORDER BY accounts.id LIMIT 1")
    assert peers["sql"] == "SELECT id, account_id, pub_key, dns_label FROM peers WHERE peers.account_id IN (?)"
    assert "one IN query per relation" in peers["orm"]["notes"] and peers["tables"] == ["peers"]
    assert main["id"] != peers["id"]


SQUIRREL = '''package store

import (
	"database/sql"

	sq "github.com/Masterminds/squirrel"
	_ "github.com/lib/pq"
)

type Builder interface {
	ToSql() (string, []any, error)
}

type dbw struct{ db *sql.DB }

func (w *dbw) SelectBuilder(dest any, b Builder) error      { return nil }
func (w *dbw) Select(dest any, q string, args ...any) error { return nil }

type ChannelStore struct {
	replica     *dbw
	tableSelect sq.SelectBuilder
}

type TeamStore struct {
	replica     *dbw
	tableSelect sq.SelectBuilder
}

func (s *ChannelStore) getQueryBuilder() sq.StatementBuilderType {
	return sq.StatementBuilder.PlaceholderFormat(sq.Dollar)
}

func channelColumns() []string {
	return []string{"Id", "TeamId", "Name"}
}

func newChannelStore() *ChannelStore {
	s := &ChannelStore{}
	s.tableSelect = s.getQueryBuilder().Select(channelColumns()...).From("Channels")
	return s
}

func newTeamStore() *TeamStore {
	s := &TeamStore{}
	s.tableSelect = sq.Select("Id").From("Teams")
	return s
}

func (s *ChannelStore) GetMany(ids []string, teamID string, includeDeleted bool) ([]string, error) {
	query := s.tableSelect.Where(sq.Eq{"Id": ids})
	if teamID != "" {
		query = query.Where(sq.Eq{"TeamId": teamID})
	}
	if !includeDeleted {
		query = query.Where(sq.Eq{"DeleteAt": 0})
	}
	query = query.OrderBy("Name").Limit(100)
	queryString, args, err := query.ToSql()
	if err != nil {
		return nil, err
	}
	var out []string
	return out, s.replica.Select(&out, queryString, args...)
}

func (s *ChannelStore) CountForTeam(teamID string) (int64, error) {
	query := s.getQueryBuilder().
		Select("count(*)").
		From("Channels c").
		LeftJoin("Teams t ON t.Id = c.TeamId").
		Where(sq.And{sq.Eq{"c.TeamId": teamID}, sq.Or{sq.Eq{"t.DeleteAt": 0}, sq.Eq{"t.Id": nil}}})
	var n int64
	return n, s.replica.SelectBuilder(&n, query)
}

func (s *ChannelStore) Archive(id string) error {
	q := s.getQueryBuilder().Update("Channels").Set("DeleteAt", 1).Set("UpdateAt", sq.Expr("UpdateAt + 1")).Where(sq.Eq{"Id": id})
	return s.replica.SelectBuilder(nil, q)
}

func (s *ChannelStore) Remove(id string) error {
	_, _, err := s.getQueryBuilder().Delete("Channels").Where("Id = ?", id).ToSql()
	return err
}

func (s *ChannelStore) Add(id, name string) error {
	_, _, err := s.getQueryBuilder().Insert("Channels").Columns("Id", "Name").Values(id, name).ToSql()
	return err
}

func (s *ChannelStore) fromParameter(query sq.SelectBuilder) error {
	_, _, err := query.Where("x = 1").ToSql()
	return err
}

func (s *TeamStore) All() error {
	return s.replica.SelectBuilder(nil, s.tableSelect.OrderBy("Id"))
}
'''


SQLBUILDER = '''package telemetry

import (
	"fmt"

	"github.com/huandu/go-sqlbuilder"
)

const DBName = "signoz_traces"
const SpanTable = "distributed_spans"

func Build(start, end uint64, service string, limit int) (string, []any) {
	sb := sqlbuilder.NewSelectBuilder()
	sb.Select("trace_id", "count() AS n")
	sb.From(fmt.Sprintf("%s.%s", DBName, SpanTable))
	sb.Where(sb.GE("timestamp", start), sb.L("timestamp", end))
	sb.Where(fmt.Sprintf("bucket >= toStartOfHour(%s)", sb.Var(start)))
	if service != "" {
		sb.Where(sb.E("service_name", service))
	}
	sb.GroupBy("trace_id")
	sb.OrderBy("n").Desc()
	sb.Limit(limit)
	query, args := sb.BuildWithFlavor(sqlbuilder.ClickHouse)
	return query, args
}
'''


def test_sqlbuilder_statement_style_and_flavor(tmp_path):
    inv = run(tmp_path, {"telemetry/sb.go": SQLBUILDER})
    site = one(inv, "Build")
    assert site["sql"] == ("SELECT trace_id, count() AS n FROM signoz_traces.distributed_spans WHERE timestamp >= ? AND timestamp < ? "
                           "AND bucket >= toStartOfHour(?) AND («service_name = ?») GROUP BY trace_id ORDER BY n DESC LIMIT ?")
    assert site["engine"] == "clickhouse" and site["parse_ok"] and site["tables"] == ["signoz_traces.distributed_spans"]
    assert site["orm"]["library"] == "sqlbuilder" and site["sink"] == "sb.BuildWithFlavor"


GOYESQL_SQL = '''-- name: get-subscriber
-- One subscriber by id.
SELECT * FROM subscribers WHERE id = $1;

-- name: query-subscribers
SELECT id, email FROM subscribers WHERE %s ORDER BY id LIMIT $1;

-- name: unused-query
SELECT 1 FROM settings;
'''


GOYESQL_GO = '''package main

import (
	"fmt"

	"github.com/jmoiron/sqlx"
	"github.com/knadh/goyesql/v2"
)

type Queries struct {
	GetSubscriber    *sqlx.Stmt ~query:"get-subscriber"~
	QuerySubscribers string     ~query:"query-subscribers"~
	Missing          *sqlx.Stmt ~query:"not-in-any-file"~
}

type App struct {
	db      *sqlx.DB
	queries *Queries
}

var _ = goyesql.Queries{}

func (a *App) Subscriber(id int) error {
	var out []int
	return a.queries.GetSubscriber.Get(&out, id)
}

func (a *App) Search(cond string) error {
	var out []int
	return a.db.Select(&out, fmt.Sprintf(a.queries.QuerySubscribers, cond), 10)
}

func (a *App) Gone() error {
	_, err := a.queries.Missing.Exec()
	return err
}
'''


XORM_ORG = """package org

import (
	"context"

	"example.com/app/models/db"
)

type User struct {
	ID   int64 ~xorm:"pk autoincr"~
	Name string
}

func (User) TableName() string { return "user" }

// A type defined from a model: the same columns, its own TableName.
type Organization User

func (Organization) TableName() string { return "user" }

func LoadUsers(ctx context.Context, ids []int64) (map[int64]*User, error) {
	users := make(map[int64]*User, len(ids))
	return users, db.GetEngine(ctx).In("id", ids).Find(&users)
}

func Chunked(ctx context.Context, ids []int64) error {
	load := func(chunk []int64) (out []*User, err error) {
		err = db.GetEngine(ctx).In("id", chunk).Find(&out)
		return out, err
	}
	_, err := load(ids)
	return err
}

func Orgs(ctx context.Context) ([]*Organization, error) {
	orgs := make([]*Organization, 0, 10)
	return orgs, db.GetEngine(ctx).Where("type = ?", 1).Find(&orgs)
}

func Iterate[Bean any](ctx context.Context, f func(ctx context.Context, bean *Bean) error) error {
	beans := make([]*Bean, 0, 10)
	return db.GetEngine(ctx).Limit(10).Find(&beans)
}

func Walk(ctx context.Context) error {
	return Iterate(ctx, func(ctx context.Context, u *User) error { return nil })
}
"""


def test_xorm_destinations_maps_named_results_derived_types_and_callback_wrappers(tmp_path):
    inv = run(tmp_path, {"models/db/db.go": XORM_DB, "models/org/org.go": XORM_ORG})
    users = 'SELECT id, name FROM "user" WHERE id IN (?)'
    assert one(inv, "LoadUsers")["sql"] == users             # Find(&map[int64]*User)
    assert one(inv, "Chunked")["sql"] == users               # the destination is a named result of a closure
    assert one(inv, "Orgs")["sql"] == 'SELECT id, name FROM "user" WHERE type = ?'
    assert one(inv, "Orgs")["orm"]["model_or_table"] == "Organization"
    walk = one(inv, "Walk")                                  # the model is the callback's parameter type
    assert walk["sql"] == 'SELECT id, name FROM "user" LIMIT 10' and "through the wrapper Iterate" in walk["orm"]["notes"]
    assert not orm(inv, "Iterate")


SQUIRREL_MORE = """package store

import sq "github.com/Masterminds/squirrel"

type EmojiStore struct {
	replica     *dbw
	emojiSelect sq.SelectBuilder
}

func newEmojiStore() *EmojiStore {
	emojiSelect := sq.Select("Id", "Name").From("Emoji").Where(sq.Eq{"DeleteAt": 0})
	return &EmojiStore{emojiSelect: emojiSelect}
}

func (s *EmojiStore) Get(id string) error {
	return s.replica.SelectBuilder(nil, s.emojiSelect.Where(sq.Eq{"Id": id}))
}

func (s *EmojiStore) Search(countOnly bool) error {
	var q sq.SelectBuilder
	if countOnly {
		q = sq.Select("count(*)").From("Emoji")
	} else {
		q = sq.Select("Id").From("Emoji")
	}
	return s.replica.SelectBuilder(nil, q.Where("DeleteAt = 0"))
}
"""


def test_squirrel_field_set_in_a_struct_literal_and_one_builder_per_branch(tmp_path):
    inv = run(tmp_path, {"store/squirrel.go": SQUIRREL, "store/emoji.go": SQUIRREL_MORE})
    assert one(inv, "(*EmojiStore).Get")["sql"] == "SELECT Id, Name FROM Emoji WHERE DeleteAt = ? AND Id = ?"
    search = one(inv, "(*EmojiStore).Search")
    assert search["sql"] == 'SELECT count(*) FROM Emoji WHERE DeleteAt = 0 /* «q = sq.Select("Id").From("Emoji")» */'
    assert search["orm"]["confidence"] == "medium" and "first branch" in search["orm"]["notes"] and search["parse_ok"]


GOYESQL_HANDLERS = """package main

import "net/http"

type Handlers struct{ app *App }

// A handler method that happens to share its name with a query field.
func (h *Handlers) GetSubscriber(w http.ResponseWriter, r *http.Request) {
	_ = h.app.Subscriber(1)
}

func routes(h *Handlers) {
	http.HandleFunc("/subscriber", h.GetSubscriber)
}
"""


def test_goyesql_a_method_with_the_name_of_a_query_field_is_not_a_query(tmp_path):
    inv = run(tmp_path, {"queries.sql": GOYESQL_SQL, "cmd/app.go": GOYESQL_GO, "cmd/handlers.go": GOYESQL_HANDLERS})
    assert not [c for c in inv["call_sites"] if c["file"] == "cmd/handlers.go"]
    assert inv["summary"]["named_queries"]["goyesql"]["uses"] == 3
    # the query itself is still one site, now traced to the route that reaches it
    get = [c for c in inv["call_sites"] if c["symbol"] == "(*App).Subscriber"]
    assert len(get) == 1 and any(o["kind"] == "http" for o in get[0]["origins"])


# ---- from test_discover_go_libraries --------------------------------------------------------------------------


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
	_write(tmp_path, {"go.mod": "module example.com/app\n\nrequire entgo.io/ent v0.14.1\n", "ent/client.go": ENT_CLIENT,
					  "ent/job/job.go": ENT_JOB, "ent/task/task.go": ENT_TASK, "store/store.go": ENT_WRITES})
	inv = discover(tmp_path)
	got = {s["symbol"].split(".")[-1]: s["sql"] for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == "ent"}
	assert got["Add"] == 'INSERT INTO "jobs" ("account_id", "status") VALUES ($1, $2) RETURNING "id"'
	assert got["Finish"].startswith('UPDATE "jobs" SET "status" = $1, "deleted_at" = $2 /* optional */ WHERE "jobs"."id" = $3')
	assert got["Archive"] == ('UPDATE "jobs" SET "status" = $2 WHERE "jobs"."account_id" = $1 AND "jobs"."deleted_at" IS NULL')
	assert got["Purge"] == 'DELETE FROM "tasks" WHERE "tasks"."job_id" = $1'


# ---- from test_discover_ent -----------------------------------------------------------------------------------


ENT_CLIENT = '''// Code generated by ent, DO NOT EDIT.

package ent

import "entgo.io/ent"

var _ ent.Hook

type Client struct {
	config
	// Job is the client for interacting with the Job builders.
	Job *JobClient
	// Task is the client for interacting with the Task builders.
	Task *TaskClient
}
'''


ENT_JOB = '''// Code generated by ent, DO NOT EDIT.

package job

const (
	Label = "job"
	FieldID = "id"
	FieldAccountID = "account_id"
	FieldStatus = "status"
	FieldCreatedAt = "created_at"
	FieldDeletedAt = "deleted_at"
	EdgeTasks = "tasks"
	Table = "jobs"
	TasksTable = "tasks"
	TasksInverseTable = "tasks"
	TasksColumn = "job_id"
)

var Columns = []string{
	FieldID,
	FieldAccountID,
	FieldStatus,
	FieldCreatedAt,
	FieldDeletedAt,
}
'''


ENT_TASK = '''// Code generated by ent, DO NOT EDIT.

package task

const (
	Label = "task"
	FieldID = "id"
	FieldJobID = "job_id"
	FieldSeverity = "severity"
	EdgeJob = "job"
	Table = "tasks"
	JobTable = "tasks"
	JobInverseTable = "jobs"
	JobColumn = "job_id"
)

var Columns = []string{
	FieldID,
	FieldJobID,
	FieldSeverity,
}
'''


ENT_APP = '''package store

import (
	"context"

	"example.com/app/ent"
	"example.com/app/ent/task"
	"example.com/app/ent/job"
	_ "github.com/lib/pq"
)

type Store struct{ db *ent.Client }

func (s *Store) Latest(ctx context.Context, org string) ([]*ent.Job, error) {
	return s.db.Job.Query().
		Where(job.AccountIDEQ(org), job.DeletedAtIsNil(), job.StatusIn("done", "failed")).
		Order(ent.Desc(job.FieldCreatedAt)).
		Limit(20).
		WithTasks().
		All(ctx)
}

func (s *Store) One(ctx context.Context, id string) (*ent.Job, error) {
	return s.db.Job.Get(ctx, id)
}

func (s *Store) Count(ctx context.Context, org string, status string) (int, error) {
	q := s.db.Task.Query().Where(task.HasJob())
	if status != "" {
		q = q.Where(task.SeverityEQ(status))
	}
	return q.Count(ctx)
}

func (s *Store) Exists(ctx context.Context, org string) (bool, error) {
	return s.db.Job.Query().Where(job.Or(job.StatusEQ("x"), job.Not(job.AccountIDNEQ(org)))).Exist(ctx)
}

func (s *Store) Make(ctx context.Context, org string) error {
	return s.db.Job.Create().SetAccountID(org).Exec(ctx)
}
'''


ENT_MAIN = '''package main

import "example.com/app/ent"

func main() { ent.Open("postgres", "dsn") }
'''


def test_ent_reads_are_translated_with_their_eager_loads(tmp_path: Path):
    files = {"go.mod": "module example.com/app\n\nrequire entgo.io/ent v0.14.1\n", "ent/client.go": ENT_CLIENT, "ent/job/job.go": ENT_JOB,
             "ent/task/task.go": ENT_TASK, "store/store.go": ENT_APP, "cmd/main.go": ENT_MAIN}
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    inv = discover(tmp_path)
    ent = [s for s in inv["call_sites"] if s.get("resolution") == "orm" and (s.get("orm") or {}).get("library") == "ent"]
    by: dict[str, list[str]] = {}
    for s in ent:
        by.setdefault(s["symbol"], []).append(s["sql"])
    cols = '"jobs"."id", "jobs"."account_id", "jobs"."status", "jobs"."created_at", "jobs"."deleted_at"'
    assert by["(*Store).Latest"] == [
        f'SELECT {cols} FROM "jobs" WHERE "jobs"."account_id" = $1 AND "jobs"."deleted_at" IS NULL AND "jobs"."status" IN ($2, $3) '
        'ORDER BY "jobs"."created_at" DESC LIMIT 20',
        'SELECT "tasks"."id", "tasks"."job_id", "tasks"."severity" FROM "tasks" WHERE "tasks"."job_id" IN («ids of the jobs rows»)'], by
    assert by["(*Store).One"] == [f'SELECT {cols} FROM "jobs" WHERE "jobs"."id" = $1 LIMIT 2']
    assert by["(*Store).Count"] == ['SELECT COUNT(*) FROM "tasks" WHERE "tasks"."job_id" IS NOT NULL AND («"tasks"."severity" = $1»)'], by
    assert by["(*Store).Exists"] == ['SELECT 1 FROM "jobs" WHERE ("jobs"."status" = $1 OR NOT ("jobs"."account_id" <> $2)) LIMIT 1']
    # writes are translated too: an INSERT of the fields the chain sets
    assert by["(*Store).Make"] == ['INSERT INTO "jobs" ("account_id") VALUES ($1) RETURNING "id"']
    orm = inv["summary"]["orm"]["libraries"]["ent"]
    assert orm["translated"] == 5 and orm["calls_seen"] == 5, orm
    assert orm["reasons"] == []
    assert {tuple(s["tables"]) for s in ent} >= {("jobs",), ("tasks",)}
    assert all(s["engine"] == "postgres" for s in ent), [s["engine"] for s in ent]
    notes = " ".join((s.get("orm") or {}).get("notes", "") for s in ent)
    assert "WithTasks: the eager load" in notes and "asks for two rows" in notes and "optional part" in notes


XORM_UNTAGGED_ID = '''package actions

type ActionRun struct {
	ID      int64
	RepoID  int64  ~xorm:"index"~
	Title   string
}

type ActionTaskStep struct {
	Name   string ~xorm:"pk"~
	TaskID int64  ~xorm:"index"~
	ID     int64
}
'''


def test_xorm_takes_an_untagged_integer_id_as_the_primary_key(tmp_path):
    """xorm makes a numeric `id` column the primary key (autoincrement) when the struct tags none: Gitea's action tables
    say only `ID int64`. CodeCop built them with no key, so its sandbox measured their lookups by id as full scans and the
    pull-request comment called three primary-key reads a problem."""
    inv = run(tmp_path, {"models/db/db.go": XORM_DB, "models/actions/run.go": XORM_UNTAGGED_ID, "main.go": MAIN})
    tables = {t["name"]: t for t in inv["tables"]}
    assert tables["action_run"]["primary_key"] == "id"
    assert tables["action_task_step"]["primary_key"] == "name"      # a tagged key stands; `id` is then a plain column
