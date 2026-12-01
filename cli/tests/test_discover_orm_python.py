"""Python ORMs (Django, SQLAlchemy): sites whose SQL is synthesised from the call. Fixtures are written here."""

from pathlib import Path

from codecop.discover import discover

DJANGO_MODELS = '''
from django.conf import settings
from django.db import models


class TimeStamped(models.Model):
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Category(TimeStamped):
    name = models.CharField(max_length=50, unique=True)
    parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE, related_name="children")


class Tag(models.Model):
    label = models.CharField(max_length=20, db_index=True)


class ProductQuerySet(models.QuerySet):
    def visible(self):
        return self.filter(hidden=False)

    def cheapest(self):
        return self.order_by("price").first()


class Product(TimeStamped):
    title = models.CharField(max_length=100, db_column="name")
    hidden = models.BooleanField(default=False)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="products")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    tags = models.ManyToManyField(Tag, related_name="products")
    meta = models.JSONField(default=dict)

    objects = ProductQuerySet.as_manager()

    class Meta:
        db_table = "shop_item"
        ordering = ["-created"]
        indexes = [models.Index(fields=["category", "-created"], name="item_cat_created")]
        unique_together = [("title", "category")]


class Review(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    stars = models.IntegerField()
    author = models.ForeignKey("auth.User", on_delete=models.CASCADE)
'''


def run(tmp_path: Path, files: dict[str, str], **settings) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path, settings=settings or None)


def lib(inv, name):
    """One library's row of the ORM coverage structure (summary.orm.libraries)."""
    return inv["summary"]["orm"]["libraries"][name]


def why(inv, name):
    return {r["reason"]: r["count"] for r in lib(inv, name)["reasons"]}


def django(tmp_path: Path, views: str, extra: dict[str, str] | None = None, **settings) -> dict:
    return run(tmp_path, {"shop/__init__.py": "", "shop/models.py": DJANGO_MODELS, "shop/views.py": views, **(extra or {})}, **settings)


def orm(inv: dict, **where) -> list[dict]:
    """ORM sites outside the shared models file (its queryset class has a statement of its own)."""
    out = []
    for c in inv["call_sites"]:
        o = c.get("orm")
        if o and c["file"] != "shop/models.py" and all(o.get(k, c.get(k)) == v for k, v in where.items()):
            out.append(c)
    return out


def sqls(inv: dict, **where) -> list[str]:
    return [c["sql"] for c in orm(inv, **where)]


# ---- Django: schema ---------------------------------------------------------------------------------------------
def test_django_models_become_tables_with_columns_and_indexes(tmp_path):
    inv = django(tmp_path, "")
    tables = {t["name"]: t for t in inv["tables"]}
    assert set(tables) == {"shop_category", "shop_tag", "shop_item", "shop_review", "shop_item_tags"}
    item = tables["shop_item"]
    # db_table, db_column, the implicit key, fields of the abstract base, `<name>_id` for foreign keys
    assert [c["name"] for c in item["columns"]] == ["id", "created", "name", "hidden", "price", "category_id", "owner_id", "meta"]
    idx = {(tuple(i["columns"]), i["unique"]) for i in item["indexes"]}
    assert (("id",), True) in idx and (("category_id",), False) in idx
    assert (("name", "category_id"), True) in idx                      # unique_together, through db_column
    assert (("category_id", "created"), False) in idx                  # Meta.indexes
    assert [c["name"] for c in tables["shop_item_tags"]["columns"]] == ["id", "product_id", "tag_id"]
    assert lib(inv, "django")["details"]["models"] == 4


# ---- Django: querysets ------------------------------------------------------------------------------------------
def test_django_filter_lookups_joins_and_terminals(tmp_path):
    inv = django(tmp_path, '''
from django.db.models import Q
from .models import Category, Product, Review


def view(request, slug):
    a = Product.objects.filter(category__name=slug, price__gte=10).exclude(owner__isnull=True).order_by("-price")[5:25]
    rows = list(a)
    n = Product.objects.filter(Q(hidden=False) | Q(title__icontains="x")).count()
    there = Review.objects.filter(product__category__parent__name="root", stars__in=[4, 5]).exists()
    one = Product.objects.get(pk=request.GET["id"])
    newest = Category.objects.filter(name__startswith="a").first()
    return rows, n, there, one, newest
''')
    (sel,) = sqls(inv, operation="select")
    assert sel == ("SELECT shop_item.id, shop_item.created, shop_item.name, shop_item.hidden, shop_item.price, shop_item.category_id, "
                   "shop_item.owner_id, shop_item.meta FROM shop_item INNER JOIN shop_category ON shop_item.category_id = shop_category.id "
                   "WHERE shop_category.name = «slug» AND shop_item.price >= 10 AND NOT (shop_item.owner_id IS NULL) "
                   "ORDER BY shop_item.price DESC LIMIT 20 OFFSET 5")
    (cnt,) = sqls(inv, operation="count")
    assert cnt == "SELECT COUNT(*) FROM shop_item WHERE (shop_item.hidden = FALSE OR UPPER(shop_item.name) LIKE UPPER('%' || 'x' || '%'))"
    (ex,) = sqls(inv, operation="exists")
    assert ex == ("SELECT 1 AS a FROM shop_review INNER JOIN shop_item ON shop_review.product_id = shop_item.id INNER JOIN shop_category "
                  "ON shop_item.category_id = shop_category.id INNER JOIN shop_category T4 ON shop_category.parent_id = T4.id "
                  "WHERE T4.name = 'root' AND shop_review.stars IN (4, 5) LIMIT 1")
    (get,) = sqls(inv, operation="get")
    assert get.endswith("FROM shop_item WHERE shop_item.id = «request.GET['id']» LIMIT 21")
    (first,) = sqls(inv, operation="first")
    assert first.endswith("WHERE shop_category.name LIKE 'a' || '%' ORDER BY shop_category.id ASC LIMIT 1")
    for s in orm(inv):
        assert s["resolution"] == "orm" and s["parse_ok"] and s["orm"]["library"] == "django" and s["orm"]["confidence"] == "high"
        assert s["symbol"] == "view" and s["language"] == "python"
    assert {s["orm"]["model_or_table"] for s in orm(inv)} == {"shop.Product", "shop.Review", "shop.Category"}


def test_django_annotate_aggregate_values_subquery_and_writes(tmp_path):
    inv = django(tmp_path, '''
from django.db.models import Count, F, Sum
from .models import Category, Product, Review


def stats(cat):
    top = list(Category.objects.annotate(n=Count("products")).filter(n__gt=3).values("name", "n"))
    total = Review.objects.filter(product__category=cat).aggregate(s=Sum("stars"))
    sub = Review.objects.filter(stars=5).values("product_id")
    best = list(Product.objects.filter(id__in=sub).values_list("title", flat=True))
    Product.objects.filter(category=cat).update(price=F("price") * 2, hidden=True)
    Review.objects.filter(stars__lt=2).delete()
    Review.objects.bulk_create([Review(stars=1)])
    Product.objects.bulk_update([], ["price", "hidden"])
    r, created = Review.objects.get_or_create(product_id=1, author_id=2, defaults={"stars": 5})
    return top, total, best, r
''')
    by_op = {}
    for s in orm(inv):
        by_op.setdefault(s["orm"]["operation"], []).append(s["sql"])
    assert "SELECT shop_category.name, COUNT(shop_item.id) AS n FROM shop_category LEFT OUTER JOIN shop_item ON shop_category.id = " \
           "shop_item.category_id GROUP BY shop_category.id HAVING COUNT(shop_item.id) > 3" in by_op["select"]
    assert "SELECT shop_item.name FROM shop_item WHERE shop_item.id IN (SELECT U0.product_id FROM shop_review U0 WHERE U0.stars = 5) " \
           "ORDER BY shop_item.created DESC" in by_op["select"]
    assert by_op["aggregate"] == ["SELECT SUM(shop_review.stars) AS s FROM shop_review INNER JOIN shop_item ON shop_review.product_id = "
                                  "shop_item.id WHERE shop_item.category_id = «cat»"]
    assert by_op["update"] == ["UPDATE shop_item SET price = (shop_item.price * 2), hidden = TRUE WHERE shop_item.category_id = «cat»"]
    assert by_op["delete"] == ["DELETE FROM shop_review WHERE shop_review.stars < 2"]
    assert by_op["bulk_create"][0].startswith("INSERT INTO shop_review (product_id, stars, author_id) VALUES («")
    assert by_op["bulk_update"][0].startswith("UPDATE shop_item SET price = CASE WHEN shop_item.id = «")
    # get_or_create is two statements at one place: the lookup, then the insert that runs only on a miss
    assert by_op["get"] == ["SELECT shop_review.id, shop_review.product_id, shop_review.stars, shop_review.author_id FROM shop_review "
                            "WHERE shop_review.product_id = 1 AND shop_review.author_id = 2 LIMIT 21"]
    assert by_op["insert"] == ["INSERT INTO shop_review (product_id, stars, author_id) VALUES (1, 5, 2)"]
    statements = {s["orm"]["operation"]: s["statement"] for s in orm(inv)}
    assert statements["update"] == "update" and statements["delete"] == "delete" and statements["insert"] == "insert"
    assert all(s["parse_ok"] for s in orm(inv))


def test_django_chain_across_statements_conditional_filter_and_helper(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def base(owner):
    return Product.objects.visible().filter(owner=owner)


def listing(request, owner):
    qs = base(owner)
    if request.GET.get("q"):
        qs = qs.filter(title__icontains=request.GET["q"])
    qs = qs.order_by("title")
    return [p.title for p in qs]
''')
    (s,) = [c for c in orm(inv) if c["symbol"] == "listing"]
    # the custom queryset method and the helper are followed; the filter applied on one branch is a run-time part
    assert s["sql"] == ("SELECT shop_item.id, shop_item.created, shop_item.name, shop_item.hidden, shop_item.price, shop_item.category_id, "
                        "shop_item.owner_id, shop_item.meta FROM shop_item WHERE shop_item.hidden = FALSE AND shop_item.owner_id = «owner» "
                        "AND «optional: UPPER(shop_item.name) LIKE UPPER('%' || request.GET['q'] || '%')» ORDER BY shop_item.name ASC")
    assert s["orm"]["confidence"] == "medium" and "run-time condition" in s["orm"]["notes"]
    assert s["line"] == 14 and not s["in_loop"] and s["parse_ok"] and s["tables"] == ["shop_item"]


def test_django_select_related_joins_and_prefetch_is_one_statement_per_relation(tmp_path):
    inv = django(tmp_path, '''
from django.db.models import Prefetch
from .models import Product, Review


def page():
    qs = Product.objects.select_related("category").prefetch_related("tags", Prefetch("review_set", queryset=Review.objects.filter(stars__gte=4)))
    for p in qs:
        print(p.category.name, [t.label for t in p.tags.all()], p.review_set.all())
''')
    got = orm(inv)
    assert [s["orm"]["operation"] for s in got] == ["select", "prefetch", "prefetch"]
    assert len({s["line"] for s in got}) == 1                               # all at the place the queryset runs
    assert "INNER JOIN shop_category ON shop_item.category_id = shop_category.id" in got[0]["sql"] and "shop_category.name" in got[0]["sql"]
    assert got[1]["sql"] == ("SELECT shop_tag.id, shop_tag.label FROM shop_tag INNER JOIN shop_item_tags ON shop_tag.id = shop_item_tags.tag_id "
                             "WHERE shop_item_tags.product_id IN («shop_item.id of the rows above»)")
    assert got[2]["sql"] == ("SELECT shop_review.id, shop_review.product_id, shop_review.stars, shop_review.author_id FROM shop_review "
                             "WHERE shop_review.product_id IN («shop_item.id of the rows above») AND shop_review.stars >= 4")
    assert "one IN query per relation" in got[1]["orm"]["notes"]
    # the loop reads only what was loaded: no lazy-load site, and the reads are counted as served
    assert lib(inv, "django")["details"]["related_reads_served_by_prefetch"] == 2
    assert lib(inv, "django")["details"]["lazy_load_sites"] == 0


def test_django_lazy_relation_access_in_a_loop_is_the_n_plus_one(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def report():
    out = []
    for p in Product.objects.filter(hidden=False):
        out.append((p.category.name, p.category_id, p.review_set.count(), list(p.tags.all())))
    return out
''')
    loop = [s for s in orm(inv) if s["in_loop"]]
    assert {s["orm"]["operation"] for s in loop} == {"lazy_load", "count", "select"}
    (lazy,) = [s for s in loop if s["orm"]["operation"] == "lazy_load"]
    assert lazy["sql"] == ("SELECT shop_category.id, shop_category.created, shop_category.name, shop_category.parent_id FROM shop_category "
                           "WHERE shop_category.id = «p.category_id» LIMIT 21")
    assert lazy["orm"]["confidence"] == "medium" and "select_related" in lazy["orm"]["notes"] and "in_loop" in lazy["flags"]
    (cnt,) = [s for s in loop if s["orm"]["operation"] == "count"]
    assert cnt["sql"] == "SELECT COUNT(*) FROM shop_review WHERE shop_review.product_id = «p.pk»"
    assert "one query per row" in cnt["orm"]["notes"]
    (outer,) = [s for s in orm(inv) if not s["in_loop"]]
    assert outer["orm"]["operation"] == "select" and outer["line"] == 7
    # `p.category_id` alone reads the column already loaded: exactly one lazy site
    assert lib(inv, "django")["details"]["lazy_load_sites"] == 1


def test_django_lazy_load_on_typed_rows_from_outside_is_low_confidence(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def names(products: list[Product]):
    return [p.owner.username for p in products]
''')
    (s,) = orm(inv, operation="lazy_load")
    assert s["orm"]["confidence"] == "low" and "assumed" in s["orm"]["notes"] and s["in_loop"]
    assert s["tables"] == ["auth_user"]


def test_django_custom_manager_statement_is_reported_where_it_is_called(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def cheapest_visible(ids):
    for i in ids:
        Product.objects.filter(category_id=i).cheapest()
''')
    (s,) = [c for c in orm(inv) if c["symbol"] == "cheapest_visible"]
    assert s["orm"]["operation"] == "first" and s["in_loop"] and "sent inside cheapest()" in s["orm"]["notes"]
    assert s["sql"].endswith("FROM shop_item WHERE shop_item.category_id = «i» ORDER BY shop_item.price ASC LIMIT 1")


def test_django_unknown_things_are_counted_never_guessed(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def f(model, qs, field):
    a = model.objects.filter(pk=1).count()
    b = qs.select_related("category").values_list("id", flat=True)
    c = list(Product.objects.filter(no_such_field=1, **{field: 2}))
    d = Product.objects.frobnicate()
    return a, list(b), c, d
''')
    d = lib(inv, "django")
    # (one more call seen and translated: the statement inside the models file's queryset class)
    assert d["calls_seen"] == 5 and d["translated"] == 2 and d["not_translated"] == 3
    reasons = why(inv, "django")
    assert reasons["receiver is a variable holding a model class"] == 1
    assert reasons["receiver type unknown (no model could be attached to the variable)"] == 1
    assert any("not a queryset method" in r for r in reasons)
    (s,) = orm(inv)
    # a lookup that names no field stays a run-time part, and the site says so
    # (braces of Python source are written as parentheses inside a run-time part, so they never read as SQL parameters)
    assert s["sql"].endswith("FROM shop_item WHERE «no_such_field=1» AND «**(field: 2)» ORDER BY shop_item.created DESC")
    assert s["engine"] == "" 
    assert s["orm"]["confidence"] == "medium" and "no_such_field" in s["orm"]["notes"] and s["parse_ok"]


def test_django_ids_do_not_depend_on_formatting_or_position(tmp_path):
    a = django(tmp_path / "a", '''
from .models import Product


def f(x):
    return Product.objects.filter(category_id=x, hidden=False).count()
''')
    b = django(tmp_path / "b", '''
from .models import Product

# moved down, reformatted


def f(x):
    return (
        Product.objects
        .filter(
            category_id = x,
            hidden=False,
        )
        .count()
    )
''')
    (sa,), (sb,) = orm(a), orm(b)
    assert sa["sql"] == sb["sql"] and sa["id"] == sb["id"] and sa["stable_id"] == sb["stable_id"] and sa["line"] != sb["line"]


def test_django_sites_trace_through_a_drf_viewset_and_a_celery_task(tmp_path):
    inv = django(tmp_path, '''
from rest_framework import viewsets
from rest_framework.routers import DefaultRouter
from celery import shared_task

from .models import Product


def visible_products(owner):
    return list(Product.objects.filter(owner=owner, hidden=False))


class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.all()

    def list(self, request):
        return visible_products(request.user)


@shared_task
def nightly():
    return Product.objects.filter(hidden=True).count()


router = DefaultRouter()
router.register(r"products", ProductViewSet)
''')
    (helper,) = [s for s in orm(inv) if s["symbol"] == "visible_products"]
    assert any(o["kind"] == "http" for o in helper["origins"])
    (task,) = [s for s in orm(inv) if s["symbol"] == "nightly"]
    assert any(o["kind"] == "job" for o in task["origins"])
    (cls_level,) = [s for s in orm(inv) if s["symbol"] == "ProductViewSet"]
    assert "class-level queryset" in cls_level["orm"]["notes"] and cls_level["orm"]["confidence"] == "medium"


def test_django_raw_sql_is_still_found_by_the_string_extractor(tmp_path):
    inv = django(tmp_path, '''
from django.db import connection
from .models import Product


def raw(x):
    rows = list(Product.objects.raw("SELECT * FROM shop_item WHERE price > %s", [x]))
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM shop_review WHERE stars = %s", [x])
    return rows
''')
    found = [c for c in inv["call_sites"] if not c.get("orm")]
    assert {tuple(c["tables"]) for c in found} == {("shop_item",), ("shop_review",)}
    assert orm(inv) == []
    assert any("raw SQL" in r for r in why(inv, "django"))


def test_orm_setting_off_and_test_files_left_out_by_default(tmp_path):
    views = "from .models import Product\n\n\ndef f():\n    return Product.objects.count()\n"
    tests = {"shop/tests/test_views.py": "from shop.models import Product\n\n\ndef test_f():\n    assert Product.objects.count() == 0\n"}
    inv = django(tmp_path / "a", views, tests)
    assert [s["file"] for s in orm(inv)] == ["shop/views.py"]
    assert lib(inv, "django")["details"]["test_files_not_read"] == 1
    with_tests = django(tmp_path / "b", views, tests, orm_tests=True)
    assert sorted(s["file"] for s in orm(with_tests)) == ["shop/tests/test_views.py", "shop/views.py"]
    assert [s["is_test"] for s in orm(with_tests) if "tests" in s["file"]] == [True]
    off = django(tmp_path / "c", views, orm=False)
    assert orm(off) == [] and off["summary"]["orm_calls"] == {}
    assert all("orm" not in c for c in off["call_sites"])


# ---- SQLAlchemy -------------------------------------------------------------------------------------------------
SA_MODELS = '''
from sqlalchemy import Column, ForeignKey, Index, Integer, String, Table, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Team(Base):
    __tablename__ = "team"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    members = relationship("User", back_populates="team")


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column("email_address", String(120), index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("team.id"))
    active: Mapped[bool]
    team = relationship("Team", back_populates="members")
    posts = relationship("Post", back_populates="author")

    __table_args__ = (Index("ix_users_team_active", "team_id", "active"), UniqueConstraint("email_address", "team_id"))


class Post(Base):
    __tablename__ = "post"
    id = Column(Integer, primary_key=True)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    title = Column(String)
    author = relationship(User, back_populates="posts")


audit = Table("audit_log", Base.metadata, Column("id", Integer, primary_key=True), Column("user_id", Integer, ForeignKey("users.id")),
              Column("action", String), Index("ix_audit_user", "user_id"))
'''


def sa(tmp_path: Path, service: str, extra: dict[str, str] | None = None) -> dict:
    return run(tmp_path, {"app/__init__.py": "", "app/models.py": SA_MODELS, "app/service.py": service, **(extra or {})})


def test_sqlalchemy_models_tables_and_alembic_become_schema(tmp_path):
    inv = sa(tmp_path, "", {"migrations/versions/0001_init.py": '''
import sqlalchemy as sa
from alembic import op


def upgrade():
    op.create_table("job", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("state", sa.String(20), nullable=False))
    op.add_column("job", sa.Column("queue", sa.String(50)))
    op.create_index("ix_job_state_queue", "job", ["state", "queue"], unique=False)
    with op.batch_alter_table("users") as batch_op:
        batch_op.create_index("ix_users_email_lower", ["email_address"], unique=True)


def downgrade():
    op.drop_table("job")
'''})
    tables = {t["name"]: t for t in inv["tables"]}
    assert set(tables) == {"team", "users", "post", "audit_log", "job"}
    assert [c["name"] for c in tables["users"]["columns"]] == ["id", "email_address", "team_id", "active"]
    idx = {(i["name"], tuple(i["columns"]), i["unique"]) for i in tables["users"]["indexes"]}
    assert ("ix_users_team_active", ("team_id", "active"), False) in idx
    assert ("", ("email_address", "team_id"), True) in idx and ("", ("id",), True) in idx
    assert ("ix_users_email_lower", ("email_address",), True) in idx          # added by the migration to a model's table
    assert [c["name"] for c in tables["job"]["columns"]] == ["id", "state", "queue"]
    assert ("ix_job_state_queue", ("state", "queue"), False) in {(i["name"], tuple(i["columns"]), i["unique"]) for i in tables["job"]["indexes"]}
    assert ("ix_audit_user", ("user_id",), False) in {(i["name"], tuple(i["columns"]), i["unique"]) for i in tables["audit_log"]["indexes"]}


def test_sqlalchemy_select_2_0_style(tmp_path):
    inv = sa(tmp_path, '''
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Post, Team, User


def active_users(session: Session, team_name: str, q: str | None = None):
    stmt = select(User).join(Team).where(Team.name == team_name, User.active.is_(True))
    if q:
        stmt = stmt.where(User.email.ilike(q))
    stmt = stmt.order_by(User.email.desc()).limit(50)
    return session.scalars(stmt).all()


def counts(session):
    sub = select(Post.author_id).where(Post.title == "z").subquery()
    rows = session.execute(select(User.id, func.count(Post.id).label("n")).join(Post, Post.author_id == User.id)
                           .where(User.id.in_([1, 2])).group_by(User.id).having(func.count(Post.id) > 2)).all()
    return rows, session.execute(select(User.id).join(sub, sub.c.author_id == User.id)).all()
''')
    (a,) = [c for c in orm(inv) if c["symbol"] == "active_users"]
    assert a["sql"] == ("SELECT users.id, users.email_address, users.team_id, users.active FROM users JOIN team ON users.team_id = team.id "
                        "WHERE team.name = «team_name» AND users.active IS TRUE AND «optional: LOWER(users.email_address) LIKE LOWER(q)» "
                        "ORDER BY users.email_address DESC LIMIT 50")
    assert a["line"] == 13 and a["orm"]["confidence"] == "medium" and a["orm"]["library"] == "sqlalchemy" and a["parse_ok"]
    b = [c["sql"] for c in orm(inv) if c["symbol"] == "counts"]
    assert b == ["SELECT users.id, COUNT(post.id) AS n FROM users JOIN post ON post.author_id = users.id WHERE users.id IN (1, 2) "
                 "GROUP BY users.id HAVING COUNT(post.id) > 2",
                 "SELECT users.id FROM users JOIN (SELECT post.author_id FROM post WHERE post.title = 'z') AS anon_1 ON anon_1.author_id = users.id"]
    d = lib(inv, "sqlalchemy")
    assert d["calls_seen"] == d["translated"] == 4 and d["not_translated"] == 0


def test_sqlalchemy_query_1_x_style_and_writes(tmp_path):
    inv = sa(tmp_path, '''
from sqlalchemy import delete, func, insert, update

from .models import Post, User, audit


def legacy(session, uid):
    user = session.query(User).filter_by(id=uid).first()
    n = session.query(Post).filter(Post.author_id == uid, Post.title.like("a%")).count()
    session.query(Post).filter(Post.author_id == uid).delete()
    session.execute(insert(Post).values(author_id=uid, title="x"))
    session.execute(update(User).where(User.id == uid).values(active=False))
    session.execute(delete(audit).where(audit.c.user_id == uid))
    return user, n, session.get(User, uid)
''')
    got = {(c["orm"]["operation"], c["sql"]) for c in orm(inv)}
    assert got == {
        ("first", "SELECT users.id, users.email_address, users.team_id, users.active FROM users WHERE users.id = «uid» LIMIT 1"),
        ("count", "SELECT COUNT(*) AS count_1 FROM (SELECT post.id, post.author_id, post.title FROM post WHERE post.author_id = «uid» "
                  "AND post.title LIKE 'a%') AS anon_1"),
        ("delete", "DELETE FROM post WHERE post.author_id = «uid»"),
        ("insert", "INSERT INTO post (author_id, title) VALUES («uid», 'x')"),
        ("update", "UPDATE users SET active = FALSE WHERE users.id = «uid»"),
        ("delete", "DELETE FROM audit_log WHERE audit_log.user_id = «uid»"),
        ("get", "SELECT users.id, users.email_address, users.team_id, users.active FROM users WHERE users.id = «uid»"),
    }
    assert all(c["parse_ok"] and c["resolution"] == "orm" for c in orm(inv))


def test_sqlalchemy_eager_loads_and_lazy_relationship_in_a_loop(tmp_path):
    inv = sa(tmp_path, '''
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from .models import Team, User


def eager(session):
    return session.execute(select(Team).options(selectinload(Team.members)).where(Team.id.in_([1, 2]))).scalars().all()


def joined(session):
    for user in session.query(User).options(joinedload(User.team)):
        print(user.team.name)


def n_plus_one(session):
    for team in session.scalars(select(Team)).all():
        print(len(team.members))
''')
    e = [c for c in orm(inv) if c["symbol"] == "eager"]
    assert [c["orm"]["operation"] for c in e] == ["select", "eager_load"]
    assert e[1]["sql"] == "SELECT users.id, users.email_address, users.team_id, users.active FROM users WHERE users.team_id IN («team.id of the rows above»)"
    assert "one IN query per relationship" in e[1]["orm"]["notes"]
    (j,) = [c for c in orm(inv) if c["symbol"] == "joined"]
    assert j["sql"].endswith("FROM users LEFT OUTER JOIN team team_1 ON users.team_id = team_1.id")     # one statement, no lazy load
    n = [c for c in orm(inv) if c["symbol"] == "n_plus_one"]
    assert [(c["orm"]["operation"], c["in_loop"]) for c in n] == [("select", False), ("lazy_load", True)]
    assert n[1]["sql"] == "SELECT users.id, users.email_address, users.team_id, users.active FROM users WHERE users.team_id = «team.id»"
    assert n[1]["orm"]["confidence"] == "medium"
    assert lib(inv, "sqlalchemy")["details"]["lazy_load_sites"] == 1


def test_sqlalchemy_text_is_left_to_the_string_extractor_and_unknown_is_counted(tmp_path):
    inv = sa(tmp_path, '''
from sqlalchemy import select, text


def f(session, model, stmt):
    session.execute(text("SELECT id FROM users WHERE active"))
    session.execute(stmt)
    return session.scalars(select(model)).all()
''')
    assert {c["sql"] for c in inv["call_sites"] if c["sql"]} == {"SELECT id FROM users WHERE active"}
    assert orm(inv) == []
    reasons = why(inv, "sqlalchemy")
    assert any("built outside the function" in r for r in reasons) and any("not a model" in r for r in reasons)


def test_a_project_module_named_like_the_library_does_not_shadow_it(tmp_path):
    inv = sa(tmp_path, '''
from sqlalchemy import select

from .models import User


def f(session):
    return session.scalars(select(User.id).where(User.active.is_(True))).all()
''', {"app/utils/__init__.py": "", "app/utils/sqlalchemy.py": "def select(*a):\n    return None\n"})
    assert [c["sql"] for c in orm(inv)] == ["SELECT users.id FROM users WHERE users.active IS TRUE"]


def test_django_engine_from_settings_abstract_models_and_queryset_constructors(tmp_path):
    inv = django(tmp_path, '''
import clickhouse_connect
from .models import Product
from .scoped import Note


def f(client):
    client.query("SELECT count() FROM events FINAL WHERE toDate(ts) = today()")
    client.query("SELECT uniq(user_id) FROM events PREWHERE team_id = 1")
    client.command("CREATE TABLE shop_item (id UInt64, name String) ENGINE = MergeTree ORDER BY id")     # a ClickHouse mirror
    return Product.objects.filter(hidden=False).count(), Note.objects.unscoped().filter(body="x").first()
''', {"shop/settings.py": 'DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "shop"}}\n',
      "shop/scoped.py": '''
from django.db import models


class ScopedQuerySet(models.QuerySet):
    pass


class ScopedManager(models.Manager):
    def unscoped(self):
        return self._queryset_class(self.model, using=self._db)


class Scoped(models.Model):
    objects = ScopedManager()

    class Meta:
        abstract = True

    def touch(self):
        type(self).objects.filter(pk=self.pk).update(body="")
        self.save()


class Note(Scoped):
    body = models.TextField()
'''})
    got = {s["orm"]["operation"]: s for s in orm(inv)}
    # the ORM's statements go to the engine the settings name, though the file's other statements are ClickHouse
    assert {s["engine"] for s in orm(inv)} == {"postgres"} and got["count"]["engine_basis"] == "hint"
    assert {c["engine"] for c in inv["call_sites"] if not c.get("orm")} == {"clickhouse"}
    assert got["first"]["sql"] == "SELECT shop_note.id, shop_note.body FROM shop_note WHERE shop_note.body = 'x' ORDER BY shop_note.id ASC LIMIT 1"
    # nothing is emitted for the abstract base (it has no table): its methods name no model
    assert all("scoped" not in t for s in orm(inv) for t in s["tables"])
    assert "shop_scoped" not in {t["name"] for t in inv["tables"]}


def test_sqlalchemy_cte_subquery_columns_exists_and_in_place_tables(tmp_path):
    inv = sa(tmp_path, '''
import sqlalchemy as sa
from sqlalchemy import exists, func, select

from .models import Post, User


def f(session, uid):
    ranked = select(Post.author_id, func.count(Post.id).label("n")).group_by(Post.author_id).cte("ranked")
    top = session.execute(select(ranked.c.author_id).where(ranked.c.n > 3)).all()
    has = session.scalar(select(exists().where(User.id == uid)))
    n = session.scalar(select(func.count()).where(Post.author_id == uid))
    jobs = sa.table("job", sa.column("id"), sa.column("state"))
    session.execute(sa.update(jobs).where(jobs.c.state == "new").values(state="queued"))
    return top, has, n
''')
    assert [c["sql"] for c in orm(inv)] == [
        "WITH ranked AS (SELECT post.author_id, COUNT(post.id) AS n FROM post GROUP BY post.author_id) SELECT ranked.author_id FROM ranked "
        "WHERE ranked.n > 3",
        "SELECT EXISTS (SELECT 1 FROM users WHERE users.id = «uid»)",
        "SELECT COUNT(*) FROM post WHERE post.author_id = «uid»",
        "UPDATE job SET state = 'queued' WHERE job.state = 'new'",
    ]
    assert [c["tables"] for c in orm(inv)] == [["post"], ["users"], ["post"], ["job"]] and all(c["parse_ok"] for c in orm(inv))


def test_django_cached_queryset_read_in_a_loop_runs_once_and_computed_update_fields(tmp_path):
    inv = django(tmp_path, '''
from .models import Product, Tag


def f(orders, fields):
    tags = Tag.objects.filter(label="x")
    for o in orders:
        send(o, tags)                      # the same queryset object: its rows are fetched once
        n = tags.count()                   # a new statement on every pass
        p = Product.objects.get(pk=o)
        p.save(update_fields=fields)
        p.save(update_fields=["price"])
''')
    by_op = {s["orm"]["operation"]: s for s in orm(inv) if s["orm"]["operation"] != "update"}
    assert not by_op["select"]["in_loop"] and by_op["count"]["in_loop"] and by_op["get"]["in_loop"]
    updates = [s["sql"] for s in orm(inv, operation="update")]
    assert updates == ["UPDATE shop_item SET «each column in fields» = «its value» WHERE shop_item.id = «p.pk»",
                       "UPDATE shop_item SET price = «p.price» WHERE shop_item.id = «p.pk»"]
