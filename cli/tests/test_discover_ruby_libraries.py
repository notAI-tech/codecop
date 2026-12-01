"""Ruby / ActiveRecord discovery: models, scopes, enums, associations, schema.rb, raw SQL."""

from __future__ import annotations

from codecop.discover import discover

SCHEMA = '''ActiveRecord::Schema[7.1].define(version: 1) do
  create_table "accounts", force: :cascade do |t|
    t.string "username", null: false
    t.string "domain"
    t.datetime "created_at", null: false
    t.datetime "updated_at", null: false
  end

  create_table "statuses", force: :cascade do |t|
    t.bigint "account_id", null: false
    t.integer "visibility", default: 0
    t.datetime "deleted_at"
    t.datetime "created_at", null: false
    t.datetime "updated_at", null: false
    t.index ["account_id"], name: "index_statuses_on_account_id"
  end
end
'''

MODELS = {
    "app/models/application_record.rb": "class ApplicationRecord < ActiveRecord::Base\n  primary_abstract_class\nend\n",
    "app/models/account.rb": '''class Account < ApplicationRecord
  has_many :statuses
  scope :local, -> { where(domain: nil) }
end
''',
    "app/models/status.rb": '''class Status < ApplicationRecord
  belongs_to :account
  enum :visibility, { public: 0, unlisted: 1 }, suffix: :visibility
  scope :recent, -> { reorder(id: :desc) }
  scope :by_account, ->(a) { where(account: a) }
end
''',
    "app/services/feed.rb": '''class Feed
  def call(account, ids)
    Status.where(account: account).public_visibility.recent.limit(20).pluck(:id)
    Account.local.where("username ILIKE ?", "a%").count
    scope = Status.where(id: ids)
    scope = scope.by_account(account) if account
    scope.to_a
    Status.where(account_id: 1).update_all(visibility: :unlisted)
    a = Account.find(1)
    a.statuses.where(visibility: 1).exists?
    ActiveRecord::Base.connection.execute(<<~SQL.squish)
      DELETE FROM statuses WHERE deleted_at < now()
    SQL
  end
end
''',
    "spec/models/status_spec.rb": "Status.where(id: 1).first\n",
}


def test_activerecord_sites(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.rb").write_text(SCHEMA)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "database.yml").write_text("default: &default\n  adapter: postgresql\n")
    for rel, text in MODELS.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    inv = discover(tmp_path)
    sites = [s for s in inv["call_sites"] if s["file"] == "app/services/feed.rb"]
    sql = {s["line"]: s["sql"] for s in sites if s["sql"]}
    assert sql[3] == ('SELECT "statuses"."id" FROM "statuses" WHERE "statuses"."account_id" = «account» AND '
                      '"statuses"."visibility" = 0 ORDER BY "statuses"."id" DESC LIMIT 20')
    assert sql[4] == ('SELECT COUNT(*) FROM "accounts" WHERE "accounts"."domain" IS NULL AND (username ILIKE \'a%\')')
    # a relation held in a local and refined under a condition: the base and the variant
    at7 = sorted(s["sql"] for s in sites if s["line"] == 7)
    assert at7 == ['SELECT "statuses".* FROM "statuses" WHERE "statuses"."id" IN («ids»)',
                   'SELECT "statuses".* FROM "statuses" WHERE "statuses"."id" IN («ids») AND "statuses"."account_id" = «account»']
    assert sql[8] == 'UPDATE "statuses" SET "visibility" = 1 WHERE "statuses"."account_id" = 1'
    assert sql[10] == ('SELECT 1 AS one FROM "statuses" WHERE "statuses"."account_id" = «a.id» AND "statuses"."visibility" = 1 LIMIT 1')
    assert sql[11] == "DELETE FROM statuses WHERE deleted_at < now()"
    orm = [s for s in sites if s.get("orm")]
    assert all(s["orm"]["library"] == "activerecord" and s["orm"]["mechanism"] == "orm_api" for s in orm)
    assert all(s["engine"] == "postgres" for s in orm)
    assert not any(s["file"].startswith("spec/") and s.get("orm") for s in inv["call_sites"])
    tables = {t["name"]: t for t in inv["tables"]}
    assert {c["name"] for c in tables["statuses"]["columns"]} >= {"id", "account_id", "visibility", "deleted_at"}
    assert tables["statuses"]["indexes"][0]["columns"] == ["account_id"]
