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


def test_django_lazy_load_on_typed_rows_from_outside_is_low_confidence(tmp_path):
    inv = django(tmp_path, '''
from .models import Product


def names(products: list[Product]):
    return [p.owner.username for p in products]
''')
    (s,) = orm(inv, operation="lazy_load")
    assert s["orm"]["confidence"] == "low" and "assumed" in s["orm"]["notes"] and s["in_loop"]
    assert s["tables"] == ["auth_user"]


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


def test_sqlalchemy_async_stack_with_a_repository_layer(tmp_path):
    inv = run(tmp_path, {"app/__init__.py": "", "app/db.py": '''
from typing import Annotated, TypeVar
from fastapi import Depends
from sqlalchemy import ForeignKey, String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, declared_attr, mapped_column

T = TypeVar("T")
PrimaryKey = Annotated[T, mapped_column(primary_key=True)]
Indexed = Annotated[T, mapped_column(index=True)]
str_50 = Annotated[str, mapped_column(String(50))]
FKOwner = Annotated[int, mapped_column(ForeignKey("owner.id"))]
maker = async_sessionmaker(create_async_engine("postgresql+asyncpg://x"))


class Base(DeclarativeBase):
    @declared_attr.directive
    def __tablename__(cls) -> str:
        return cls.__name__.lower()


async def get_db():
    async with maker() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db)]
''', "app/models.py": '''
from sqlalchemy.orm import Mapped, relationship

from .db import Base, FKOwner, Indexed, PrimaryKey, str_50


class Owner(Base):
    id: Mapped[PrimaryKey[int]]
    email: Mapped[Indexed[str_50]]
    pets: Mapped[list["Pet"]] = relationship(back_populates="owner")


class Pet(Base):
    id: Mapped[PrimaryKey[int]]
    owner_id: Mapped[FKOwner]
    owner: Mapped[Owner] = relationship(back_populates="pets")
    toys: Mapped[list["Toy"]] = relationship()


class Toy(Base):
    id: Mapped[PrimaryKey[int]]
    pet_id: Mapped[int] = mapped_column(ForeignKey("pet.id"))
'''.replace("from sqlalchemy.orm import Mapped, relationship", "from sqlalchemy import ForeignKey\nfrom sqlalchemy.orm import Mapped, mapped_column, relationship"),
        "app/repos.py": '''
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from .models import Owner, Pet


class Repo[M]:
    def __init__(self, model: type[M]):
        self.model = model

    async def _one(self, db, stmt):
        return (await db.execute(stmt.limit(1))).scalar_one_or_none()


class OwnerRepo(Repo[Owner]):
    def __init__(self):
        super().__init__(Owner)

    async def by_email(self, db, email, strict):
        if strict:
            stmt = select(self.model).where(self.model.email == email)
        else:
            stmt = select(self.model).where(getattr(self.model, "email").ilike(email))
        return await self._one(db, stmt)

    async def with_pets(self, db):
        rows = await db.scalars(select(Owner).options(selectinload(Owner.pets).selectinload(Pet.toys)))
        return [(o.email, [p.toys for p in o.pets]) for o in rows]


def names(owners: list[Owner]):
    return [p.id for o in owners for p in o.pets]
''', "app/api.py": '''
from fastapi import APIRouter

from .db import DbSession
from .repos import OwnerRepo

router = APIRouter()


@router.get("/owners")
async def owners(db: DbSession, email: str):
    return await OwnerRepo().by_email(db, email, True)
'''})
    tables = {t["name"]: t for t in inv["tables"]}
    assert set(tables) == {"owner", "pet", "toy"}
    assert tables["owner"]["primary_key"] == "id" and [c["type"] for c in tables["owner"]["columns"]] == ["int", "String"]
    assert ("", ("email",), False) in {(i["name"], tuple(i["columns"]), i["unique"]) for i in tables["owner"]["indexes"]}
    by = {}
    for c in orm(inv):
        by.setdefault(c["symbol"], []).append((c["orm"]["operation"], c["sql"]))
    # both branches are statements of the helper call that sends them; the bound model names the table
    assert by["OwnerRepo.by_email"] == [
        ("select", "SELECT owner.id, owner.email FROM owner WHERE owner.email = «email»"),
        ("select", "SELECT owner.id, owner.email FROM owner WHERE LOWER(owner.email) LIKE LOWER(«email»)")]
    # each link of a chained loader option is one IN query, and nothing here can load lazily under asyncio
    assert [op for op, _ in by["OwnerRepo.with_pets"]] == ["select", "eager_load", "eager_load"]
    assert by["OwnerRepo.with_pets"][2][1] == "SELECT toy.id, toy.pet_id FROM toy WHERE toy.pet_id IN («pet.id of the rows above»)"
    assert "names" not in by and lib(inv, "sqlalchemy")["details"]["lazy_load_sites"] == 0
    # the route reaches the session dependency through the Annotated alias, and the repository through the call
    assert {o["name"] for c in orm(inv) if c["symbol"] == "OwnerRepo.by_email" for o in c["origins"]} == {"GET /owners"}
    assert any(e["name"] == "GET /owners" for e in inv["entry_points"])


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


# ---- from test_discover_prisma_py -----------------------------------------------------------------------------


SCHEMA = '''datasource client {
  provider = "postgresql"
  url      = env("DATABASE_URL")
}

generator client_py {
  provider = "prisma-client-py"
}

model LiteLLM_TeamTable {
  team_id    String   @id @default(uuid())
  team_alias String?
  org_id     String?
  created_at DateTime @default(now()) @map("created_at")
  keys       LiteLLM_VerificationToken[]
}

model LiteLLM_VerificationToken {
  token      String   @id
  key_name   String?
  user_id    String?
  team_id    String?
  spend      Float    @default(0.0)
  expires    DateTime?
  team       LiteLLM_TeamTable? @relation(fields: [team_id], references: [team_id])
}
'''


APP = '''from typing import Optional


class Proxy:
    def __init__(self, prisma_client):
        self.prisma_client = prisma_client

    async def get_key(self, hashed: str):
        return await self.prisma_client.db.litellm_verificationtoken.find_unique(where={"token": hashed}, include={"team": True})

    async def keys_of(self, user_id: str, teams: list, limit: int):
        return await self.prisma_client.db.litellm_verificationtoken.find_many(
            where={"user_id": user_id, "team_id": {"in": teams}, "expires": None, "OR": [{"spend": {"gt": 10}}, {"key_name": {"contains": "x", "mode": "insensitive"}}]},
            order={"spend": "desc"},
            take=limit,
        )

    async def count_team(self, team_id: str):
        for t in [team_id]:
            await self.prisma_client.db.litellm_verificationtoken.count(where={"team_id": t})

    async def teams(self, where: dict):
        return await self.prisma_client.db.litellm_teamtable.find_many(where=where, include={"keys": True})

    async def rename(self, team_id: str):
        await self.prisma_client.db.litellm_teamtable.update(where={"team_id": team_id}, data={"team_alias": "x"})
'''


def test_python_prisma_reads_are_translated(tmp_path: Path):
    (tmp_path / "schema.prisma").write_text(SCHEMA)
    (tmp_path / "proxy").mkdir()
    (tmp_path / "proxy" / "keys.py").write_text(APP)
    (tmp_path / "requirements.txt").write_text("prisma==0.11.0\n")
    inv = discover(tmp_path)
    got = [s for s in inv["call_sites"] if s.get("resolution") == "orm"]
    by: dict[str, list[str]] = {}
    for s in got:
        by.setdefault(s["symbol"].split(".")[-1], []).append(s["sql"])
    cols = '"token", "key_name", "user_id", "team_id", "spend", "expires"'
    assert by["get_key"] == [f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "token" = $1 LIMIT 1',
                             'SELECT "team_id", "team_alias", "org_id", "created_at" FROM "LiteLLM_TeamTable" WHERE "team_id" IN («team_id of the LiteLLM_VerificationToken rows»)'], by
    assert by["keys_of"] == [f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "user_id" = $1 AND "team_id" IN («teams») AND "expires" IS NULL '
                             'AND ("spend" > $2 OR "key_name" ILIKE $3) ORDER BY "spend" DESC LIMIT «limit»'], by
    assert by["count_team"] == ['SELECT COUNT(*) FROM "LiteLLM_VerificationToken" WHERE "team_id" = $1']
    assert next(s for s in got if s["symbol"].endswith("count_team"))["in_loop"] is True
    teams = by["teams"]
    assert teams[0].startswith('SELECT "team_id"') and "WHERE «where»" in teams[0]
    assert teams[1] == f'SELECT {cols} FROM "LiteLLM_VerificationToken" WHERE "team_id" IN («keys of the LiteLLM_TeamTable rows»)'
    assert "rename" not in by
    assert all(s["engine"] == "postgres" for s in got)
    summary = inv["summary"]["orm"]["libraries"]["prisma_py"]
    assert summary["translated"] == 4 and summary["calls_seen"] == 5, summary


# ---- from test_discover_python_libraries ----------------------------------------------------------------------


PEEWEE_MODELS = '''
from peewee import Model, CharField, IntegerField, ForeignKeyField, DateTimeField, SqliteDatabase

db = SqliteDatabase("app.db")


class Camera(Model):
    name = CharField(primary_key=True, max_length=20)

    class Meta:
        database = db


class Event(Model):
    camera = ForeignKeyField(Camera, backref="events")
    label = CharField(max_length=20)
    score = IntegerField()
    start_time = DateTimeField()

    class Meta:
        database = db
        table_name = "events"
'''


PEEWEE_USE = '''
from app.models import Event, Camera


def recent(camera, limit):
    rows = (Event.select(Event.id, Event.label)
            .where((Event.camera == camera) & (Event.score >= 50))
            .order_by(Event.start_time.desc())
            .limit(limit))
    return list(rows)


def drop(ids):
    Event.delete().where(Event.id << ids).execute()


def bump(label):
    Event.update(score=Event.score + 1).where(Event.label == label).execute()


def one(event_id):
    return Event.get(Event.id == event_id)


def add(name):
    Camera.create(name=name)


def joined():
    return [e for e in Event.select().join(Camera).where(Camera.name == "front")]
'''


def _sites(inv, lib):
    return [s for s in inv["call_sites"] if (s.get("orm") or {}).get("library") == lib]


def test_peewee_calls_become_sql(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "models.py").write_text(PEEWEE_MODELS)
    (tmp_path / "app" / "views.py").write_text(PEEWEE_USE)
    inv = discover(tmp_path)
    by_symbol = {s["symbol"]: s["sql"] for s in _sites(inv, "peewee")}
    assert by_symbol["recent"] == ("SELECT events.id, events.label FROM events WHERE (events.camera_id = «camera» AND events.score >= 50) "
                                   "ORDER BY events.start_time DESC LIMIT «limit»")
    assert by_symbol["drop"] == "DELETE FROM events WHERE events.id IN («ids»)"
    assert by_symbol["bump"] == "UPDATE events SET score = (events.score + 1) WHERE events.label = «label»"
    assert by_symbol["one"].endswith("FROM events WHERE events.id = «event_id» LIMIT 1")
    assert by_symbol["add"] == "INSERT INTO camera (name) VALUES («name»)"
    assert "INNER JOIN camera ON events.camera_id = camera.name WHERE camera.name = 'front'" in by_symbol["joined"]
    s = _sites(inv, "peewee")[0]
    assert s["orm"]["mechanism"] in ("orm_api", "orm_api_in_loop") and s["engine"] == "sqlite"
    tables = {t["name"]: t for t in inv["tables"]}
    assert [c["name"] for c in tables["events"]["columns"]] == ["id", "camera_id", "label", "score", "start_time"]
    assert tables["camera"]["primary_key"] == "name"


DJANGO = '''
from django.db import models
from django import forms


class Site(models.Model):
    slug = models.SlugField()
    name = models.CharField(max_length=50)


class SiteForm(forms.Form):
    site = forms.ModelChoiceField(queryset=Site.objects.all())
    sites = forms.ModelMultipleChoiceField(queryset=Site.objects.all(), to_field_name="slug")
'''


def test_django_choice_field_queryset_is_the_validation_statement(tmp_path: Path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "__init__.py").write_text("")
    (tmp_path / "shop" / "models.py").write_text(DJANGO)
    inv = discover(tmp_path)
    sqls = sorted(s["sql"] for s in _sites(inv, "django"))
    assert any(q.endswith("WHERE shop_site.id = «value submitted to the field» LIMIT 21") for q in sqls)
    assert any(q.endswith("WHERE shop_site.slug IN («values submitted to the field»)") for q in sqls)


def test_write_only_collection_select_keeps_owner_and_filters(tmp_path):
    inv = run(tmp_path, {"models.py": '''
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, WriteOnlyMapped, mapped_column, relationship, Session
class Base(DeclarativeBase):
    pass
class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column("account_key", primary_key=True)
    items: WriteOnlyMapped["Item"] = relationship()
    custom: WriteOnlyMapped["Item"] = relationship(primaryjoin="Account.id == Item.account_id")
    def active(self, session: Session):
        query = self.items.select().where(Item.active == True)
        return session.scalars(query)
    def unsupported(self, session: Session):
        return session.scalars(self.custom.select())
class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(sa.ForeignKey(Account.id))
    active: Mapped[bool] = mapped_column()
'''})
    sql, = [s["sql"] for s in inv["call_sites"] if s.get("sql")]
    assert "WHERE items.account_id = " in sql and " AND items.active = TRUE" in sql


def test_peewee_filter_helpers_keep_terminal_operation(tmp_path):
    (tmp_path / "events.py").write_text(PEEWEE_MODELS + """
def positive(query):
    query = query.where(Event.score > 0)
    return query

class Store:
    def filter_events(self, query, label):
        if label:
            query = query.where(Event.label == label)
        return query

    def count_events(self, label):
        items = Event.select().where(Event.score < 10)
        items = self.filter_events(items, label)
        return items.count()

    def has_events(self):
        items = Event.select()
        return positive(items).exists()

    def distinct_labels(self):
        return Event.select(Event.label).distinct().limit(1).count(clear_limit=True)

    def first_page(self, label):
        items = Event.select().order_by(Event.score.desc()).limit(5)
        items = self.filter_events(items, label)
        return items.execute()
""")
    sites = _sites(discover(tmp_path), "peewee")
    assert len(sites) == 4
    by_method = {s["symbol"].split(".")[-1]: s["sql"] for s in sites}
    assert by_method["count_events"].startswith("SELECT COUNT(1) FROM (SELECT 1 FROM events ")
    assert by_method["distinct_labels"] == "SELECT COUNT(1) FROM (SELECT DISTINCT events.label FROM events) AS _wrapped"
    assert "WHERE events.score < 10 AND «optional: events.label = label»" in by_method["count_events"]
    assert by_method["has_events"] == "SELECT 1 FROM events WHERE events.score > 0 LIMIT 1"
    assert by_method["first_page"].endswith("ORDER BY events.score DESC LIMIT 5")


def test_peewee_helper_materializing_results_is_not_a_count_query(tmp_path):
    (tmp_path / "events.py").write_text(PEEWEE_MODELS + """
def materialize(query):
    query = list(query)
    return query

def occurrences(target):
    items = Event.select()
    return materialize(items).count(target)
""")
    sites = _sites(discover(tmp_path), "peewee")
    assert len(sites) == 1 and "COUNT(" not in sites[0]["sql"]
