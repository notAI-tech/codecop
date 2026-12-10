"""pop (gobuffalo): connection and query calls become statements, model structs become tables.

The fixture is synthetic: a small store in the shapes pop projects use."""

from __future__ import annotations

from pathlib import Path

from codecop.discover import discover

GO_MOD = "module example.com/shop\n\ngo 1.22\n\nrequire github.com/gobuffalo/pop/v6 v6.1.1\n"

MODELS = '''package models

import (
	"time"

	"github.com/gofrs/uuid"
)

type Basket struct {
	ID        uuid.UUID  ~db:"id"~
	OwnerRef  string     ~db:"owner_ref"~
	Note      string     ~db:"note"~
	Total     int        ~db:"total" rw:"r"~
	Lines     []Line     ~has_many:"lines" db:"-"~
	CreatedAt time.Time  ~db:"created_at"~
	UpdatedAt time.Time  ~db:"updated_at"~
}

func (Basket) TableName() string {
	return "shop.baskets"
}

type Line struct {
	ID       int64  ~db:"id"~
	BasketID uuid.UUID ~db:"basket_id"~
	Sku      string ~db:"sku"~
}

type Coupon struct {
	ID   int64  ~db:"id"~
	Code string ~db:"code"~
}

func (Coupon) TableName() string { return "coupons" }
'''

STORE = '''package models

import (
	"github.com/gobuffalo/pop/v6"
)

func FindBasket(tx *pop.Connection, id string) (*Basket, error) {
	b := &Basket{}
	err := tx.Eager("Lines").Find(b, id)
	return b, err
}

func ByOwner(tx *pop.Connection, owner string, withNote bool) ([]Basket, error) {
	var out []Basket
	q := tx.Q().Where("owner_ref = ?", owner).Order("created_at desc")
	if withNote {
		q = q.Where("note <> ''")
	}
	err := q.All(&out)
	return out, err
}

func Add(tx *pop.Connection, l *Line) error {
	return tx.Create(l)
}

func Rename(tx *pop.Connection, b *Basket) error {
	return tx.UpdateColumns(b, "note")
}

func Drop(tx *pop.Connection, l *Line) error {
	return tx.Destroy(l)
}

func Owned(tx *pop.Connection, owner string) (int, error) {
	return tx.Where("owner_ref = ?", owner).Count(&Basket{})
}

func Bump(tx *pop.Connection, id string) error {
	return tx.RawQuery("UPDATE coupons SET code = upper(code) WHERE id = ?", id).Exec()
}
'''


def test_pop_calls_become_statements_and_models_tables(tmp_path: Path) -> None:
    for rel, text in {"go.mod": GO_MOD, "models/models.go": MODELS, "models/store.go": STORE}.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text.replace("~", "`"))
    inv = discover(tmp_path)
    by: dict[str, list[str]] = {}
    for s in inv["call_sites"]:
        if (s.get("orm") or {}).get("library") == "pop":
            by.setdefault(s["symbol"].split(".")[-1], []).append(s["sql"])
    cols = "shop_baskets.id, shop_baskets.owner_ref, shop_baskets.note, shop_baskets.total, shop_baskets.created_at, shop_baskets.updated_at"
    find = by["FindBasket"]
    assert find[0] == f"SELECT {cols} FROM shop.baskets AS shop_baskets WHERE shop_baskets.id = ? LIMIT 1"
    assert find[1] == "SELECT lines.id, lines.basket_id, lines.sku FROM lines AS lines WHERE basket_id = ?"   # Eager has_many
    sel = by["ByOwner"][0]
    assert sel.startswith(f"SELECT {cols} FROM shop.baskets AS shop_baskets WHERE owner_ref = ? AND (")
    assert "«" in sel and sel.endswith("ORDER BY created_at desc")         # the conditional filter is a run-time part
    assert by["Add"] == ["INSERT INTO lines (basket_id, sku) VALUES (?, ?) RETURNING id"]
    assert by["Rename"] == ["UPDATE shop.baskets SET note = ?, updated_at = ? WHERE id = ?"]
    assert by["Drop"] == ["DELETE FROM lines WHERE id = ?"]
    assert by["Owned"][0].startswith("SELECT COUNT(*) AS row_count FROM (SELECT ")
    assert "Bump" not in by
    raw = [s for s in inv["call_sites"] if s["symbol"].endswith("Bump")]
    assert raw and raw[0]["sql"].startswith("UPDATE coupons SET code")      # RawQuery: the string extractor's sink
    names = {t["name"] for t in inv["tables"]}
    assert {"shop.baskets", "coupons", "lines"} <= names                 # TableName() models, and a model a call used
