"""Go ORMs, query builders and named queries: xorm, GORM, squirrel, go-sqlbuilder, sqlc, goyesql.

Every fixture is synthetic: small files written for these tests, in the shapes real projects use."""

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


# ------------------------------------------------------------------------------------------ xorm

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


def test_xorm_models_become_tables_with_indexes(tmp_path):
    inv = xorm_inventory(tmp_path)
    tables = {t["name"]: t for t in inv["tables"]}
    issue = tables["issue"]
    cols = [c["name"] for c in issue["columns"]]
    assert cols == ["id", "repo_id", "index", "poster_id", "title", "is_closed", "is_pull", "created_unix", "updated_unix"]
    assert issue["primary_key"] == "id"
    assert {"name": "repo_index", "columns": ["repo_id", "index"], "unique": True} in issue["indexes"]
    assert any(i["columns"] == ["poster_id"] and not i["unique"] for i in issue["indexes"])
    assert "user" in tables          # TableName() decides, not the struct's name


def test_xorm_chain_bean_conditions_and_reserved_names(tmp_path):
    inv = xorm_inventory(tmp_path)
    get = one(inv, "GetIssueByIndex")
    assert get["resolution"] == "orm" and get["statement"] == "select" and get["parse_ok"]
    assert get["sql"] == ('SELECT id, repo_id, "index", poster_id, title, is_closed, is_pull, created_unix, updated_unix FROM issue '
                          'WHERE repo_id = ? AND "index" = ? LIMIT 1')
    assert get["orm"] == {"library": "xorm", "model_or_table": "Issue", "operation": "select", "confidence": "high"}
    assert get["tables"] == ["issue"] and get["line"] == 53
    assert one(inv, "IDs")["sql"] == "SELECT id FROM issue WHERE repo_id = ?"
    assert one(inv, "CloseIssue")["sql"] == "UPDATE issue SET is_closed = ?, updated_unix = ? WHERE id = ?"


def test_xorm_conditional_filter_is_a_runtime_part_that_keeps_its_predicate(tmp_path):
    inv = xorm_inventory(tmp_path)
    count = one(inv, "CountIssues")
    assert count["sql"] == "SELECT count(*) FROM issue WHERE repo_id = ? AND («is_closed = ?»)"
    assert count["parse_ok"] and count["orm"]["operation"] == "count"


def test_xorm_join_selects_star_and_resolves_the_options_conditions(tmp_path):
    inv = xorm_inventory(tmp_path)
    issues = one(inv, "Issues")
    assert issues["sql"] == ("SELECT * FROM issue INNER JOIN repository ON issue.repo_id = repository.id WHERE is_pull = ? AND («repo_id = ?») "
                             "AND («poster_id IN (SELECT id FROM member WHERE org_id = ?)») ORDER BY issue.id DESC LIMIT 20 OFFSET 40")
    assert issues["tables"] == ["issue", "repository"]      # a table named only inside a run-time part is not listed
    assert "select_star" in issues["flags"]


def test_xorm_wrapper_is_written_at_its_callers_with_their_model(tmp_path):
    inv = xorm_inventory(tmp_path)
    assert not orm(inv, "Find") and not orm(inv, "Insert") and not orm(inv, "GetByID")      # no table of their own
    found = [c for c in orm(inv, "ListIssues") if c["sink"].startswith("db.Find")]
    assert len(found) == 1
    assert found[0]["sql"].endswith("FROM issue WHERE is_pull = ? AND («repo_id = ?») AND («poster_id IN (SELECT id FROM member WHERE org_id = ?)») "
                                    "ORDER BY id DESC")
    assert "through the wrapper Find (models/db/db.go:" in found[0]["orm"]["notes"]
    assert any(o["kind"] == "http" for o in found[0]["origins"])
    exist = [c for c in orm(inv, "ListIssues") if c["sink"].startswith("db.Exist")]
    assert exist[0]["sql"].endswith("FROM issue WHERE poster_id = ? AND repo_id = ? LIMIT 1")
    assert exist[0]["sql"].startswith("SELECT id, repo_id,")       # Exist with a struct bean runs xorm's Get statement
    assert one(inv, "NewIssue")["sql"].startswith('INSERT INTO issue (repo_id, "index", poster_id, title,')
    assert one(inv, "DeleteIssue")["sql"] == "DELETE FROM issue WHERE id = ?"
    assert one(inv, "(*Issue).LoadPoster")["sql"] == 'SELECT id, name FROM "user" WHERE id = ? LIMIT 1'
    assert inv["summary"]["orm"]["details"]["go"]["wrappers"] == 5


def test_row_loading_call_in_a_loop_is_reported_at_the_loop(tmp_path):
    inv = xorm_inventory(tmp_path)
    loop = [c for c in orm(inv, "ListIssues") if c["in_loop"]]
    assert len(loop) == 1
    assert loop[0]["line"] == 16 and loop[0]["sink"] == "issue.LoadAttributes"
    assert loop[0]["sql"] == 'SELECT id, name FROM "user" WHERE id = ? LIMIT 1'
    assert loop[0]["orm"]["confidence"] == "low"          # the statement is one call further down
    assert "N+1" in loop[0]["orm"]["notes"] and "models/issues/issue.go" in loop[0]["orm"]["notes"]
    assert "in_loop" in loop[0]["flags"]
    assert not one(inv, "(*Issue).LoadPoster")["in_loop"]   # the loader itself is not in a loop
    off = run(tmp_path, {}, settings={"orm_loop_hops": 0})
    assert not [c for c in orm(off, "ListIssues") if c["in_loop"]]


def test_nothing_is_invented_when_the_table_is_decided_at_run_time(tmp_path):
    inv = xorm_inventory(tmp_path)
    assert not orm(inv, "Dynamic")
    x = lib(inv, "xorm")
    assert why(inv, "xorm") == {"the table name is decided at run time": 1}
    assert x["calls_seen"] == x["translated"] + 1 and x["not_translated"] == 1
    assert inv["summary"]["orm_calls"]["xorm"] == x["calls_seen"]


def test_ids_do_not_depend_on_how_the_chain_is_formatted(tmp_path):
    a = xorm_inventory(tmp_path / "a")
    b = run(tmp_path / "b", {"models/db/db.go": XORM_DB, "routers/list.go": XORM_ROUTER, "main.go": MAIN,
                             "models/issues/issue.go": XORM_MODELS.replace(
                                 'db.GetEngine(ctx).Table("issue").Cols("id").Where("repo_id = ?", repoID).Find(&ids)',
                                 'db.GetEngine(ctx).\n\t\tTable("issue").\n\t\tCols("id").\n\t\tWhere("repo_id = ?",\n\t\t\trepoID).\n\t\tFind(&ids)')})
    assert one(a, "IDs")["id"] == one(b, "IDs")["id"] and one(a, "IDs")["stable_id"] == one(b, "IDs")["stable_id"]
    again = xorm_inventory(tmp_path / "a")
    assert [c["id"] for c in a["call_sites"]] == [c["id"] for c in again["call_sites"]]


# ------------------------------------------------------------------------------------------ GORM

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


def test_gorm_models_naming_and_statements(tmp_path):
    inv = run(tmp_path, {"store/gorm.go": GORM})
    tables = {t["name"]: [c["name"] for c in t["columns"]] for t in inv["tables"]}
    assert tables["accounts"] == ["id", "domain", "settings_peer_login_expiration", "deleted_at"]     # embedded with its prefix
    assert tables["peers"] == ["id", "account_id", "pub_key", "dns_label"]
    s = "(*SqlStore)."
    assert one(inv, s + "CountPeers")["sql"] == "SELECT count(*) FROM peers WHERE account_id = ? AND dns_label <> ?"
    assert one(inv, s + "SavePeer")["sql"] == "UPDATE peers SET account_id = ?, pub_key = ?, dns_label = ? WHERE id = ?"
    assert "GORM inserts instead" in one(inv, s + "SavePeer")["orm"]["notes"]
    assert one(inv, s + "CreatePeer")["sql"] == "INSERT INTO peers (id, account_id, pub_key, dns_label) VALUES (?, ?, ?, ?)"
    assert one(inv, s + "DeleteRules")["sql"] == "DELETE FROM policy_rules WHERE policy_id = ?"
    assert one(inv, s + "Touch")["sql"] == "UPDATE peers SET dns_label = ? WHERE id = ?"
    assert one(inv, s + "Domains")["sql"] == "SELECT domain FROM accounts WHERE domain <> '' ORDER BY domain LIMIT 10"
    assert all(c["parse_ok"] and c["resolution"] == "orm" for c in orm(inv))


def test_gorm_preload_is_one_site_per_statement(tmp_path):
    inv = run(tmp_path, {"store/gorm.go": GORM})
    main, peers = orm(inv, "(*SqlStore).GetAccount")
    assert main["line"] == peers["line"] == 42
    assert main["sql"] == ("SELECT id, domain, settings_peer_login_expiration, deleted_at FROM accounts WHERE id = ? "
                           "AND accounts.deleted_at IS NULL ORDER BY accounts.id LIMIT 1")
    assert peers["sql"] == "SELECT id, account_id, pub_key, dns_label FROM peers WHERE peers.account_id IN (?)"
    assert "one IN query per relation" in peers["orm"]["notes"] and peers["tables"] == ["peers"]
    assert main["id"] != peers["id"]


def test_gorm_soft_delete_conditional_clause_and_closure_session(tmp_path):
    inv = run(tmp_path, {"store/gorm.go": GORM})
    peers = one(inv, "(*SqlStore).GetAccountPeers")
    assert peers["sql"] == ("SELECT id, account_id, pub_key, dns_label FROM peers WHERE account_id = ? "
                            "/* «.Clauses(clause.Locking{ Strength: lock})» */")
    assert peers["parse_ok"] and peers["engine"] != "clickhouse"
    first, second = orm(inv, "(*SqlStore).DeleteAccount")
    assert first["sql"] == "DELETE FROM peers WHERE account_id = ?"
    assert second["sql"] == "UPDATE accounts SET deleted_at = ? WHERE accounts.id = ? AND accounts.deleted_at IS NULL"
    assert second["orm"]["operation"] == "delete" and "soft delete" in second["orm"]["notes"]


def test_gorm_raw_sql_is_left_to_the_string_extractor(tmp_path):
    inv = run(tmp_path, {"store/gorm.go": GORM})
    raw = [c for c in inv["call_sites"] if c["symbol"] == "(*SqlStore).Raw"]
    assert len(raw) == 1 and raw[0]["resolution"] == "literal" and "orm" not in raw[0]
    g = lib(inv, "gorm")
    assert g["raw_passthrough"] == 1 and g["calls_seen"] == g["translated"] == 10 and g["sites"] == 11


# ------------------------------------------------------------------------------------------ squirrel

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


def test_squirrel_base_builder_kept_on_the_store_and_extended(tmp_path):
    inv = run(tmp_path, {"store/squirrel.go": SQUIRREL})
    many = one(inv, "(*ChannelStore).GetMany")
    assert many["sql"] == ("SELECT Id, TeamId, Name FROM Channels WHERE Id IN (?) AND («TeamId = ?») AND («DeleteAt = ?») "
                           "ORDER BY Name LIMIT 100")
    assert many["sink"] == "query.ToSql" and many["line"] == 58 and many["orm"]["library"] == "squirrel"
    # the site that only knew "the SQL is in queryString" is gone: the builder behind it is written out
    assert not [c for c in inv["call_sites"] if c["symbol"] == "(*ChannelStore).GetMany" and c["sql"] is None]
    assert inv["summary"]["orm"]["details"]["go"]["unresolved_sites_replaced"] == 1
    # ... and its id lives on in the builder's site, so an earlier scan's finding can be paired with it
    assert len(many["previous_ids"]) == 1 and many["previous_ids"][0] != many["id"]
    # another store's field of the same name is another statement
    assert one(inv, "(*TeamStore).All")["sql"] == "SELECT Id FROM Teams ORDER BY Id"


def test_squirrel_statements_and_executor_calls(tmp_path):
    inv = run(tmp_path, {"store/squirrel.go": SQUIRREL})
    s = "(*ChannelStore)."
    count = one(inv, s + "CountForTeam")
    assert count["sql"] == ("SELECT count(*) FROM Channels c LEFT JOIN Teams t ON t.Id = c.TeamId "
                            "WHERE c.TeamId = ? AND (t.DeleteAt = ? OR t.Id IS NULL)")
    assert count["sink"] == "s.replica.SelectBuilder" and count["tables"] == ["Channels", "Teams"]
    assert one(inv, s + "Archive")["sql"] == "UPDATE Channels SET DeleteAt = ?, UpdateAt = UpdateAt + 1 WHERE Id = ?"
    assert one(inv, s + "Remove")["sql"] == "DELETE FROM Channels WHERE Id = ?"
    assert one(inv, s + "Add")["sql"] == "INSERT INTO Channels (Id, Name) VALUES (?, ?)"
    assert not orm(inv, s + "fromParameter")
    assert why(inv, "squirrel") == {"the builder is a parameter (query)": 1}


# ------------------------------------------------------------------------------------------ go-sqlbuilder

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


# ------------------------------------------------------------------------------------------ bun: counted

BUN = '''package store

import (
	"context"

	"github.com/uptrace/bun"
)

type Org struct {
	ID string ~bun:"id,pk"~
}

func List(ctx context.Context, db *bun.DB) ([]Org, error) {
	var out []Org
	err := db.NewSelect().Model(&out).Where("id <> ?", "").Scan(ctx)
	return out, err
}
'''


def test_bun_is_translated(tmp_path):
    # bun chains are translated (orm_go_bun.py; more in test_discover_go_libraries.py)
    inv = run(tmp_path, {"store/bun.go": BUN})
    assert [s["sql"] for s in orm(inv)] == ['SELECT org.id FROM orgs AS org WHERE id <> ?']
    assert inv["summary"]["orm_calls"] == {"bun": 1}


# ------------------------------------------------------------------------------------------ named queries

SQLC_SQL = '''-- name: ListTasks :many
SELECT * FROM tasks
WHERE tenant_id = sqlc.arg(tenant)::uuid
ORDER BY id;

-- name: CopyTasks :copyfrom
INSERT INTO tasks (id, tenant_id) VALUES ($1, $2);
'''

SQLC_GO = '''// Code generated by sqlc. DO NOT EDIT.
// source: tasks.sql

package dbsqlc

import (
	"context"

	"github.com/jackc/pgx/v5"
)

type DBTX interface {
	Query(context.Context, string, ...interface{}) (pgx.Rows, error)
}

type Queries struct{ db DBTX }

const listTasks = ~-- name: ListTasks :many
SELECT id, tenant_id, payload FROM tasks
WHERE tenant_id = $1::uuid
ORDER BY id
~

func (q *Queries) ListTasks(ctx context.Context, tenant string) error {
	_, err := q.db.Query(ctx, listTasks, tenant)
	return err
}
'''


def test_sqlc_statement_and_generated_method_are_one_site(tmp_path):
    inv = run(tmp_path, {"db/tasks.sql": SQLC_SQL, "db/dbsqlc/tasks.sql.go": SQLC_GO})
    named = [c for c in inv["call_sites"] if "ListTasks" in (c["sql"] or "")]
    assert len(named) == 1                                   # the texts differ (sqlc rewrote it), the name links them
    site = named[0]
    assert site["language"] == "go" and site["symbol"] == "(*Queries).ListTasks" and site["resolution"] == "constant"
    assert site["named_query"] == {"tool": "sqlc", "name": "ListTasks", "kind": "many", "file": "db/tasks.sql", "line": 1}
    # a statement with no generated SQL constant (pgx CopyFrom) stays where it is
    assert [c["file"] for c in inv["call_sites"] if "CopyTasks" in (c["sql"] or "")] == ["db/tasks.sql"]
    assert inv["summary"]["named_queries"] == {"sqlc": {"generated_sites_linked": 1, "generated_sites_without_source": 0},
                                               "sql_file_statements_merged": 1, "named_statements_without_code_site": 1}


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


def test_goyesql_use_of_a_named_query_is_a_site_with_its_sql(tmp_path):
    inv = run(tmp_path, {"queries.sql": GOYESQL_SQL, "cmd/app.go": GOYESQL_GO})
    get = [c for c in inv["call_sites"] if c["symbol"] == "(*App).Subscriber"]
    assert len(get) == 1 and get[0]["sql"].endswith("SELECT * FROM subscribers WHERE id = $1")
    assert get[0]["resolution"] == "file" and get[0]["sink"] == "a.queries.GetSubscriber.Get" and get[0]["tables"] == ["subscribers"]
    assert get[0]["named_query"] == {"tool": "goyesql", "name": "get-subscriber", "file": "queries.sql", "line": 1}
    search = [c for c in inv["call_sites"] if c["symbol"] == "(*App).Search"]
    assert len(search) == 1 and "WHERE «%s» ORDER BY id" in search[0]["sql"] and search[0]["resolution"] == "template"
    # the statements are reported at their uses, not again in the .sql file; one nobody uses stays in the file
    in_file = [c for c in inv["call_sites"] if c["kind"] == "sql_file"]
    assert len(in_file) == 1 and "settings" in in_file[0]["sql"]
    g = inv["summary"]["named_queries"]["goyesql"]
    assert g["uses"] == 3 and g["linked"] == 2 and g["not linked: no statement by that name in a .sql file"] == 1


# ------------------------------------------------------------------------------------------ more shapes

XORM_LABELS = """package labels

import (
	"context"

	"example.com/app/models/db"
	"xorm.io/xorm"
)

type Label struct {
	ID    int64  ~xorm:"pk autoincr"~
	Title string ~xorm:"name"~
	Color string ~xorm:"VARCHAR(7) NOT NULL DEFAULT ''"~
}

func paginate(sess db.Engine, page int) *xorm.Session {
	return sess.Limit(20, page*20)
}

func List(ctx context.Context, repoID int64, page int) ([]*Label, error) {
	sess := db.GetEngine(ctx).Where("repo_id = ?", repoID)
	sess = paginate(sess, page)
	out := make([]*Label, 0, 20)
	return out, sess.Find(&out)
}

func Find(ctx context.Context, name string, exact bool) ([]*Label, error) {
	sess := db.GetEngine(ctx)
	out := make([]*Label, 0, 20)
	if exact {
		sess.Where("name = ?", name)
		return out, sess.Find(&out)
	}
	sess.Where("name LIKE ?", name)
	return out, sess.Find(&out)
}

func CountColors(ctx context.Context) (int64, error) {
	return db.GetEngine(ctx).Table("label").Cols("color").Count()
}
"""


def test_xorm_bare_tag_word_names_the_column_and_helpers_keep_the_conditions(tmp_path):
    inv = run(tmp_path, {"models/db/db.go": XORM_DB, "models/labels/label.go": XORM_LABELS})
    label = next(t for t in inv["tables"] if t["name"] == "label")
    assert [c["name"] for c in label["columns"]] == ["id", "name", "color"]      # `xorm:"name"`; a SQL type is not a name
    # the session goes through a helper that returns it: its conditions stay, the helper's LIMIT is added
    assert one(inv, "List")["sql"] == "SELECT id, name, color FROM label WHERE repo_id = ? LIMIT 20 OFFSET ?"
    # a branch that returns does not reach the statement below it
    first, second = orm(inv, "Find")
    assert first["sql"] == "SELECT id, name, color FROM label WHERE name = ?"
    assert second["sql"] == "SELECT id, name, color FROM label WHERE name LIKE ?"
    assert one(inv, "CountColors")["sql"] == "SELECT count(color) FROM label"


GORM_MORE = """package store

import "gorm.io/gorm"

type Peer struct {
	ID        string ~gorm:"primaryKey"~
	AccountID string
	IPv6      string
	DNSLabel  string
}

type GroupPeer struct {
	GroupID   string
	PeerID    string
	AccountID string
}

type Store struct{ db *gorm.DB }

func (s *Store) ByGroups(accountID string, groupIDs []string) ([]*Peer, error) {
	sub := s.db.Model(&GroupPeer{}).Select("DISTINCT peer_id").Where("account_id = ? AND group_id IN ?", accountID, groupIDs)
	var peers []*Peer
	return peers, s.db.Where("account_id = ? AND id IN (?)", accountID, sub).Find(&peers).Error
}

func (s *Store) GroupIDs(accountID string) ([]string, error) {
	var ids []string
	return ids, s.db.Model(&GroupPeer{}).Select("DISTINCT group_id").Where("account_id = ?", accountID).Pluck("group_id", &ids).Error
}

func (s *Store) Batches() error {
	var batch []*Peer
	return s.db.Where("account_id <> ''").FindInBatches(&batch, 500, func(tx *gorm.DB, n int) error { return nil }).Error
}

func (s *Store) Usage() (int64, error) {
	var n int64
	row := s.db.Model(&Peer{}).Select("count(*)").Row()
	return n, row.Scan(&n)
}
"""


def test_gorm_naming_subquery_arguments_and_batches(tmp_path):
    inv = run(tmp_path, {"store/more.go": GORM_MORE})
    s = "(*Store)."
    assert one(inv, s + "ByGroups")["sql"] == ("SELECT id, account_id, ipv6, dns_label FROM peers WHERE account_id = ? AND id IN "
                                              "(SELECT DISTINCT peer_id FROM group_peers WHERE account_id = ? AND group_id IN ?)")
    assert one(inv, s + "ByGroups")["tables"] == ["peers", "group_peers"]
    assert one(inv, s + "GroupIDs")["sql"] == "SELECT DISTINCT group_id FROM group_peers WHERE account_id = ?"
    batches = one(inv, s + "Batches")
    assert batches["sql"] == "SELECT id, account_id, ipv6, dns_label FROM peers WHERE account_id <> '' ORDER BY peers.id LIMIT 500"
    assert "repeats per batch" in batches["orm"]["notes"]
    usage = one(inv, s + "Usage")             # Row() runs the statement; row.Scan is database/sql, not a second site
    assert usage["sql"] == "SELECT count(*) FROM peers" and usage["line"] == 38


SQLBUILDER_HELPER = """package telemetry

import "github.com/huandu/go-sqlbuilder"

func conditions(sb *sqlbuilder.SelectBuilder, svc string) {
	sb.Where(sb.E("service", svc))
}

func Spans(svc string) string {
	sb := sqlbuilder.NewSelectBuilder()
	sb.Select("span_id", "resource$$name")
	sb.From("spans")
	conds := []string{sb.GE("ts", 1), sb.LT("ts", 2)}
	sb.Where(conds...)
	conditions(sb, svc)
	sb.OrderByAsc("ts")
	q, _ := sb.BuildWithFlavor(sqlbuilder.ClickHouse)
	return q
}
"""


def test_sqlbuilder_helper_that_takes_the_builder_is_marked_not_dropped(tmp_path):
    inv = run(tmp_path, {"telemetry/helper.go": SQLBUILDER_HELPER})
    site = one(inv, "Spans")
    assert site["sql"] == "SELECT span_id, resource$name FROM spans WHERE ts >= ? AND ts < ? ORDER BY ts ASC /* «conditions(sb, svc)» */"
    assert site["orm"]["confidence"] == "medium"      # `$$` is the builder's escape for `$`: the statement has one
    assert not orm(inv, "conditions")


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


GORM_OPEN = """package store

import "gorm.io/gorm"

type Peer struct {
	ID        string ~gorm:"primaryKey"~
	AccountID string
}

type Store struct{ db *gorm.DB }

func (s *Store) UpdatePeer(p *Peer) error {
	return s.db.Where("account_id = ?", p.AccountID).Updates(p).Error
}

func seed() error {
	db, err := gorm.Open(nil, &gorm.Config{})
	if err != nil {
		return err
	}
	return db.Create(&Peer{}).Error
}
"""


def test_gorm_updates_takes_the_model_from_its_value_and_open_gives_a_session(tmp_path):
    inv = run(tmp_path, {"store/open.go": GORM_OPEN})
    assert one(inv, "(*Store).UpdatePeer")["sql"] == "UPDATE peers SET «non-zero fields of p» = ? WHERE account_id = ?"
    assert one(inv, "seed")["sql"] == "INSERT INTO peers (id, account_id) VALUES (?, ?)"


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
