"""The resultset kind's readers for Node, Go, Java and Rust: one table of snippets per library, what each read is
(shape, use, bounded). Only extraction; the verdict rules are the kind's own (a use is a win only when the proof passes)."""

from codecop.kinds.resultset import extract

CASES = [
    ("typeorm.ts", """
import { Repository, getRepository } from 'typeorm';
export class Svc {
  async count(): Promise<number> {
    const rows = await this.itemRepository.find();
    return rows.length;
  }
  async first() {
    const rows = await this.itemRepository.find({ where: { open: true } });
    return rows[0];
  }
  async page(q) {
    const qb = getRepository(Item).createQueryBuilder('i');
    qb.limit(q.limit);
    const rows = await qb.getMany();
    return rows;
  }
  async all() {
    return await getRepository(Item).createQueryBuilder('i').where('i.a = :a', { a: 1 }).getMany();
  }
  async taken() {
    const rows = await this.itemRepository.find({ take: 10 });
    return rows;
  }
  pick(list) {
    return list.find((x) => x.id === 1);
  }
}
""", [("typeorm", "count", False), ("typeorm", "first", False), ("typeorm", "returned", True), ("typeorm", "returned", False),
      ("typeorm", "returned", True)]),
    ("sequelize.js", """
const { Item } = require('./models');  // sequelize
async function total() {
  const items = await Item.findAll({ where: { open: true } });
  return items.length;
}
async function some(res) {
  const items = await Item.findAll({ limit: 5 });
  res.json(items);
}
async function send(req, res) {
  const items = await Item.findAll();
  res.json({ items });
}
""", [("sequelize", "count", False), ("sequelize", "export", True), ("sequelize", "export", False)]),
    ("builders.ts", """
import { db } from './db';
import { items } from './schema';  // drizzle-orm
export async function firstItem() {
  const rows = await db.select().from(items).where(eq(items.open, true));
  return rows[0];
}
export async function few() {
  const rows = await db.select().from(items).limit(3);
  return rows;
}
export async function names(kdb) {
  const rows = await kdb.selectFrom('items').select(['name']).execute();
  for (const r of rows) {
    console.log(r.name);
  }
}
""", [("drizzle", "first", False), ("drizzle", "returned", True), ("kysely", "loop", False)]),
    ("knexq.js", """
const knex = require('knex')(config);
async function open(res) {
  const rows = await knex('items').where({ open: true });
  const hit = rows.filter((r) => r.big);
  return hit;
}
async function one() {
  return await knex('items').where({ id: 1 }).first();
}
""", [("knex", "filter", False), ("knex", "returned", True)]),
    ("raw.ts", """
import { Pool } from 'pg';
const pool = new Pool();
export async function n() {
  const res = await pool.query('SELECT id, name FROM items WHERE open');
  return res.rows.length;
}
export async function top() {
  const { rows } = await pool.query('SELECT id FROM items ORDER BY id LIMIT 5');
  return rows;
}
export async function write() {
  await pool.query('UPDATE items SET open = false');
}
export async function tagged(sql) {
  const rows = await sql`select id from items`;
  return rows[0];
}
""", [("pg", "count", False), ("pg", "returned", True), ("postgres", "first", False)]),
    ("store.go", """
package store

func Count(db *gorm.DB) int {
	var items []Item
	db.Where("open = ?", true).Find(&items)
	return len(items)
}

func One(db *gorm.DB) Item {
	var item Item
	db.Where("id = ?", 1).Find(&item)
	return item
}

func Page(db *gorm.DB) []Item {
	var items []Item
	db.Limit(10).Find(&items)
	return items
}

func Names(db *sqlx.DB) ([]string, error) {
	var names []string
	err := db.Select(&names, "SELECT name FROM items")
	return names, err
}

func First(ctx context.Context, conn *pgx.Conn) (Item, error) {
	rows, _ := conn.Query(ctx, "SELECT id, name FROM items")
	items, err := pgx.CollectRows(rows, pgx.RowToStructByName[Item])
	if err != nil {
		return Item{}, err
	}
	return items[0], nil
}

func Read(db *sql.DB) ([]Item, error) {
	rows, err := db.Query("SELECT id, name FROM items")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Item
	for rows.Next() {
		var it Item
		if err := rows.Scan(&it.ID, &it.Name); err != nil {
			return nil, err
		}
		out = append(out, it)
	}
	return out, nil
}

func Ent(ctx context.Context, c *ent.Client) (int, error) {
	items, err := c.Item.Query().Where(item.Open(true)).All(ctx)
	if err != nil {
		return 0, err
	}
	total := 0
	for _, it := range items {
		total += it.Size
	}
	return total, nil
}

func Bun(ctx context.Context, db *bun.DB) ([]Item, error) {
	var items []Item
	err := db.NewSelect().Model(&items).Where("open").Scan(ctx, &items)
	return items, err
}
""", [("gorm", "count", False), ("gorm", "returned", True), ("sqlx", "returned", False), ("pgx", "first", False),
      ("rows", "returned", False), ("ent", "loop", False), ("bun", "returned", False)]),
    ("Repo.java", """
package app;

class ItemService {
    int count() {
        List<Item> items = itemRepository.findAll();
        return items.size();
    }

    Page<Item> page(Pageable pageable) {
        return itemRepository.findAll(pageable);
    }

    Item first(EntityManager em) {
        List<Item> items = em.createQuery("select i from Item i", Item.class).getResultList();
        return items.get(0);
    }

    List<Item> some(EntityManager em) {
        return em.createQuery("select i from Item i", Item.class).setMaxResults(5).getResultList();
    }

    void names(DSLContext ctx) {
        for (ItemRecord r : ctx.selectFrom(ITEM).where(ITEM.OPEN).fetch()) {
            System.out.println(r.getName());
        }
    }

    Optional<Item> byName(String n) {
        Optional<Item> hit = itemRepository.findByName(n);
        return hit;
    }

    List<Item> open() {
        List<Item> items = itemMapper.selectOpen();
        return items;
    }

    List<Item> jdbc(ResultSet rs) throws SQLException {
        List<Item> out = new ArrayList<>();
        while (rs.next()) {
            out.add(new Item(rs.getLong(1)));
        }
        return out;
    }

    boolean any() {
        return jdbcTemplate.queryForList("select id from items").isEmpty();
    }
}
""", [("spring-data", "count", False), ("spring-data", "returned", True), ("jpa", "first", False), ("jpa", "returned", True),
      ("jooq", "loop", False), ("mybatis", "returned", False), ("jdbc", "returned", False), ("jdbc", "test", False)]),
    ("store.rs", """
use sqlx::PgPool;
// diesel and sea_orm are named so their reads are read

async fn count(db: &PgPool) -> Result<usize, sqlx::Error> {
    let rows = sqlx::query!("select id from items").fetch_all(db).await?;
    Ok(rows.len())
}

async fn top(db: &PgPool) -> Result<Vec<Item>, sqlx::Error> {
    let rows = sqlx::query_as!(Item, r#"select id from items order by id limit 5"#)
        .fetch_all(db)
        .await?;
    Ok(rows)
}

async fn tags(db: &PgPool) -> Result<Json<Body>, Error> {
    let tags = sqlx::query_scalar!("select tag from tags").fetch_all(db).await?;
    Ok(Json(Body { tags }))
}

fn first(conn: &mut PgConnection) -> QueryResult<Item> {
    let rows = items::table.filter(items::open.eq(true)).load::<Item>(conn)?;
    Ok(rows.into_iter().next().unwrap())
}

async fn sum(db: &DatabaseConnection) -> Result<i64, DbErr> {
    let rows = item::Entity::find().filter(item::Column::Open.eq(true)).all(db).await?;
    let mut total = 0;
    for r in rows {
        total += r.size;
    }
    Ok(total)
}
""", [("sqlx", "count", False), ("sqlx", "returned", True), ("sqlx", "export", False), ("diesel", "first", False),
      ("seaorm", "loop", False)]),
]


def test_reads_per_library(tmp_path):
    langs = {"ts": "typescript", "js": "typescript", "go": "go", "java": "java", "rs": "rust"}
    wrong = []
    for name, src, want in CASES:
        (tmp_path / name).write_text(src)
        got = sorted(extract.sites(tmp_path, {langs[name.rsplit(".", 1)[1]]: [name]}), key=lambda s: s["line"])
        got = [(s["shape"], s["use"], s["bounded"]) for s in got]
        if got != want:
            wrong.append((name, got, want))
        (tmp_path / name).unlink()
    assert not wrong, "\n".join(f"{n}:\n  got  {g}\n  want {w}" for n, g, w in wrong)
