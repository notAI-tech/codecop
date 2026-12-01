"""Entry points of frameworks that register handlers in shapes the first rules did not read."""

from test_origins import GO_MOD, kinds, names, run, site


def test_go_combo_routes_take_the_path_of_the_combo_and_one_entry_per_verb(tmp_path):
    inv = run(tmp_path, {
        "go.mod": GO_MOD,
        "routers/api.go": '''package routers

func Routes(m *web.Router) {
	m.Group("/repos/{owner}/{repo}", func() {
		m.Group("/pulls", func() {
			m.Combo("").Get(ListPullRequests).
				Post(reqToken(), bind(CreateOption{}), CreatePullRequest)
			m.Get("/pinned", ListPinned)
		})
		m.Combo("/labels/{id}").Get(GetLabel).Patch(reqToken(), EditLabel).Delete(DeleteLabel)
	})
}

func ListPullRequests(ctx *Context)  { db.Query("SELECT * FROM pull_request WHERE base_repo_id = 1") }
func CreatePullRequest(ctx *Context) { db.Exec("INSERT INTO pull_request VALUES (1)") }
func ListPinned(ctx *Context)        { db.Query("SELECT * FROM pinned_pull") }
func GetLabel(ctx *Context)          { db.Query("SELECT * FROM label WHERE id = 1") }
func EditLabel(ctx *Context)         { db.Exec("UPDATE label SET name = 'x'") }
func DeleteLabel(ctx *Context)       { db.Exec("DELETE FROM label WHERE id = 1") }
''',
    })
    assert names(site(inv, "FROM pull_request WHERE")) == ["GET /repos/{owner}/{repo}/pulls"]
    assert names(site(inv, "INTO pull_request")) == ["POST /repos/{owner}/{repo}/pulls"]
    assert names(site(inv, "FROM pinned_pull")) == ["GET /repos/{owner}/{repo}/pulls/pinned"]
    assert names(site(inv, "SELECT * FROM label")) == ["GET /repos/{owner}/{repo}/labels/{id}"]
    assert names(site(inv, "UPDATE label")) == ["PATCH /repos/{owner}/{repo}/labels/{id}"]
    assert names(site(inv, "DELETE FROM label")) == ["DELETE /repos/{owner}/{repo}/labels/{id}"]
    assert kinds(site(inv, "FROM pull_request WHERE")) == {"http"}


ACTIX = '''
use actix_web::{web, HttpResponse};
use sqlx::PgPool;

pub trait Perform {
    async fn perform(&self, pool: &PgPool) -> Result<(), sqlx::Error>;
}

pub struct GetPosts;
pub struct GetPost;
pub struct Unrouted;

impl Perform for GetPosts {
    async fn perform(&self, pool: &PgPool) -> Result<(), sqlx::Error> {
        sqlx::query("SELECT id FROM post ORDER BY published DESC").fetch_all(pool).await?;
        Ok(())
    }
}

impl Perform for GetPost {
    async fn perform(&self, pool: &PgPool) -> Result<(), sqlx::Error> {
        sqlx::query("SELECT id FROM post WHERE id = $1").fetch_one(pool).await?;
        Ok(())
    }
}

impl Perform for Unrouted {
    async fn perform(&self, pool: &PgPool) -> Result<(), sqlx::Error> {
        sqlx::query("SELECT id FROM post_report").fetch_all(pool).await?;
        Ok(())
    }
}

async fn route_get<Data>(data: web::Query<Data>, pool: web::Data<PgPool>) -> HttpResponse
where
    Data: Perform + Send + 'static,
{
    data.perform(&pool).await.unwrap();
    HttpResponse::Ok().finish()
}

async fn health(pool: web::Data<PgPool>) -> HttpResponse {
    sqlx::query("SELECT 1 FROM site").fetch_one(pool.get_ref()).await.unwrap();
    HttpResponse::Ok().finish()
}

pub fn config(cfg: &mut web::ServiceConfig) {
    cfg.service(
        web::scope("/api/v3")
            .service(
                web::scope("/post")
                    .wrap(limit())
                    .route("", web::get().to(route_get::<GetPost>))
                    .route("/list", web::get().to(route_get::<GetPosts>)),
            )
            .service(web::resource("/health").route(web::get().to(health))),
    );
}
'''


def test_actix_web_scopes_and_a_generic_handler_made_for_one_type(tmp_path):
    inv = run(tmp_path, {"src/routes.rs": ACTIX,
                         "Cargo.toml": '[package]\nname = "x"\n[dependencies]\nactix-web = "4"\nsqlx = { version = "0.7", features = ["postgres"] }\n'})
    assert names(site(inv, "ORDER BY published")) == ["GET /api/v3/post/list"]
    assert names(site(inv, "FROM post WHERE id")) == ["GET /api/v3/post"]
    assert names(site(inv, "FROM site")) == ["GET /api/v3/health"]
    # a type no route was made for is not reached by the routes of the others
    assert not [o for o in site(inv, "FROM post_report")["origins"] if o["name"].startswith("GET /api/v3/post") and o.get("verified", True)]


DJ_MODELS = ("from django.db import models\n\n\nclass Region(models.Model):\n    name = models.CharField(max_length=50)\n\n"
             "    class Meta:\n        app_label = 'dcim'\n\n\nclass Site(models.Model):\n    name = models.CharField(max_length=50)\n"
             "    region = models.ForeignKey(Region, on_delete=models.CASCADE)\n\n    class Meta:\n        app_label = 'dcim'\n")
GENERIC = '''from django.views.generic import View


class ObjectListView(View):
    queryset = None

    def get(self, request):
        return list(self.queryset)


class ObjectEditView(View):
    queryset = None

    def get(self, request, pk):
        return self.queryset.get(pk=pk)

    def post(self, request, pk):
        return self.queryset.filter(pk=pk).update(name="x")
'''
NETBOX_VIEWS = '''from utilities.views import register_model_view
from . import generic
from .models import Region, Site


@register_model_view(Region, "list", path="", detail=False)
class RegionListView(generic.ObjectListView):
    queryset = Region.objects.filter(name__startswith="eu")


@register_model_view(Site, "add", detail=False)
@register_model_view(Site, "edit")
class SiteEditView(generic.ObjectEditView):
    queryset = Site.objects.select_related("region")


class Unregistered(generic.ObjectListView):
    queryset = Site.objects.filter(name="nowhere")
'''


def test_a_class_decorator_registers_a_view_and_its_class_level_queryset_is_reached_through_the_framework(tmp_path):
    inv = run(tmp_path, {"dcim/__init__.py": "", "dcim/models.py": DJ_MODELS, "dcim/generic.py": GENERIC, "dcim/views.py": NETBOX_VIEWS})
    http = {e["name"] for e in inv["entry_points"] if e["kind"] == "http"}
    assert http == {"GET Region", "GET Site/add", "POST Site/add", "GET Site/edit", "POST Site/edit"}
    region = site(inv, "dcim_region.name LIKE")
    assert [(o["name"], o["verified"], o["via"]["kind"]) for o in region["origins"]] == [("GET Region", False, "framework")]
    assert region["role"] == "app" and region.get("origin_count_certain", 0) == 0          # a guess, and said so
    edit = site(inv, "JOIN dcim_region")
    assert {o["name"] for o in edit["origins"]} == {"GET Site/add", "POST Site/add", "GET Site/edit", "POST Site/edit"}
    assert not [o for o in site(inv, "'nowhere'")["origins"] if o["kind"] == "http"]      # a view nothing registers


DRF_SERIALIZERS = '''from django.db import connection
from rest_framework import serializers


class TileSerializer(serializers.Serializer):
    def get_count(self, obj):
        with connection.cursor() as c:
            c.execute("SELECT count(*) FROM tiles WHERE dashboard_id = %s", [obj.id])

    def update(self, instance, validated_data):
        self._delete_related(instance)
        return instance

    def _delete_related(self, instance):
        with connection.cursor() as c:
            c.execute("DELETE FROM tiles WHERE dashboard_id = %s", [instance.id])


class BasicSerializer(serializers.Serializer):
    def to_representation(self, obj):
        with connection.cursor() as c:
            c.execute("SELECT name FROM owners WHERE id = %s", [obj.owner_id])


class OrphanSerializer(serializers.Serializer):
    def get_x(self, obj):
        with connection.cursor() as c:
            c.execute("SELECT x FROM orphans")
'''
DRF_VIEWS = '''from rest_framework import viewsets
from rest_framework.routers import DefaultRouter
from .serializers import BasicSerializer, TileSerializer


class DashboardViewSet(viewsets.ModelViewSet):
    serializer_class = TileSerializer

    def list(self, request):
        return None


class OwnerViewSet(viewsets.ReadOnlyModelViewSet):
    def get_serializer_class(self):
        return BasicSerializer if self.action == "list" else TileSerializer


router = DefaultRouter()
router.register("dashboards", DashboardViewSet)
router.register("owners", OwnerViewSet)
'''


def test_drf_serializer_methods_are_reached_from_the_views_actions_as_a_framework_guess(tmp_path):
    inv = run(tmp_path, {"api/__init__.py": "", "api/serializers.py": DRF_SERIALIZERS, "api/views.py": DRF_VIEWS})
    http = {e["name"] for e in inv["entry_points"] if e["kind"] == "http"}
    # the actions ModelViewSet serves without a method in the repository are entry points too
    assert {"GET dashboards", "PUT dashboards", "PATCH dashboards", "POST dashboards", "DELETE dashboards", "GET owners"} == http
    count = site(inv, "SELECT count(*) FROM tiles")
    assert count["origins"] and all(o["verified"] is False and o["via"]["kind"] == "framework" for o in count["origins"])
    assert "Django REST framework" in count["origins"][0]["via"]["framework"]
    # a read method: every action that returns the object, not the one that deletes it
    assert {o["name"] for o in count["origins"]} <= {"GET dashboards", "PUT dashboards", "PATCH dashboards", "POST dashboards", "GET owners"}
    assert count["origin_count"] == 7       # list, retrieve, create, update, partial_update of one view; list, retrieve of the other
    delete = site(inv, "DELETE FROM tiles")                       # reached through update(): the write actions only
    assert {o["name"] for o in delete["origins"]} == {"PUT dashboards", "PATCH dashboards"}
    assert delete["origins"][0]["hops"] == 2 and delete["role"] == "app"
    assert {o["name"] for o in site(inv, "FROM owners")["origins"]} == {"GET owners"}
    assert not [o for o in site(inv, "FROM orphans")["origins"] if o["kind"] == "http"]        # a serializer no view names


def test_a_route_written_as_a_regular_expression_is_shown_with_named_parameters():
    from codecop.discover.origins import _http_name, _readable_route
    assert _readable_route(r"^(?P<organization_id_or_slug>[^/]+)/explore/(?P<id>\d+)/$") == "/{organization_id_or_slug}/explore/{id}/"
    assert _readable_route(r"^api/0/projects/(?P<project>[\w_-]+)/keys/(?P<key_id>[^\/]+)/?$") == "/api/0/projects/{project}/keys/{key_id}"
    assert _readable_route(r"^users/(\d+)/files/(?:raw)/([a-z]+)\.json$") == "/users/{}/files/raw/{}.json"
    assert _readable_route(r"^(?P<a>(?:x|y)(?:[0-9]+))/$") == "/{a}/"            # nested groups stay inside their parameter
    assert _readable_route(r"^…/(?P<slug>[^/]+)/$") == "…/{slug}/"                # a prefix that is not known stays marked
    # what is not a regular expression is not touched
    for plain in ("/users/{id}", "users/<int:pk>/", "/v1/items/:id", "/files/*path", ""):
        assert _readable_route(plain) == plain
    assert _http_name("GET", r"^(?P<org>[^/]+)/teams/$") == "GET /{org}/teams/"
    assert _http_name("", "GET /users/{id}") == "GET /users/{id}"


def test_django_re_path_entry_points_are_named_by_the_readable_route(tmp_path):
    inv = run(tmp_path, {
        "app/urls.py": 'from django.urls import re_path\nfrom . import views\n\nurlpatterns = [\n'
                       '    re_path(r"^(?P<org_slug>[^/]+)/members/(?P<member_id>\\d+)/$", views.member),\n]\n',
        "app/views.py": 'from django.db import connection\n\n\ndef member(request, org_slug, member_id):\n'
                        '    with connection.cursor() as c:\n        c.execute("SELECT id FROM members WHERE id = %s", [member_id])\n',
    })
    assert names(site(inv, "FROM members")) == ["ANY /{org_slug}/members/{member_id}/"]


GRAPHENE = '''import graphene
from django.db import connection


class BaseType(graphene.ObjectType):
    pass


class ProductType(BaseType):
    name = graphene.String()

    @staticmethod
    def resolve_variants(root, info):
        with connection.cursor() as c:
            c.execute("SELECT id FROM variants WHERE product_id = %s", [root.id])

    def helper(self):
        with connection.cursor() as c:
            c.execute("SELECT 1 FROM unreached")


class Query(graphene.ObjectType):
    products = graphene.List(ProductType)

    def resolve_products(root, info):
        return load_products()


class ProductCreate(graphene.Mutation):
    @classmethod
    def perform_mutation(cls, root, info, **data):
        with connection.cursor() as c:
            c.execute("INSERT INTO products (name) VALUES (%s)", [data["name"]])


class NotGraphQL:
    def resolve_thing(self):
        with connection.cursor() as c:
            c.execute("SELECT id FROM things")


def load_products():
    with connection.cursor() as c:
        c.execute("SELECT id FROM products WHERE visible")
'''


def test_graphene_resolvers_and_mutations_are_entry_points(tmp_path):
    inv = run(tmp_path, {"shop/schema.py": GRAPHENE})
    assert names(site(inv, "FROM variants")) == ["GRAPHQL ProductType.variants"]
    assert names(site(inv, "FROM products WHERE visible")) == ["GRAPHQL Query.products"]
    assert names(site(inv, "INSERT INTO products")) == ["GRAPHQL ProductCreate"]
    assert kinds(site(inv, "FROM variants")) == {"http"} and site(inv, "FROM variants")["role"] == "app"
    for needle in ("FROM unreached", "FROM things"):          # not a resolver; not a GraphQL type
        assert not [o for o in site(inv, needle)["origins"] if o["kind"] == "http"]


def test_atproto_xrpc_methods_registered_with_server_add(tmp_path):
    inv = run(tmp_path, {
        "package.json": '{"dependencies": {"@atproto/xrpc-server": "1.0.0", "pg": "8.0.0"}}',
        "src/db.ts": 'import { Pool } from "pg";\nexport const pool = new Pool();\n',
        "src/api/getSession.ts": '''import { pool } from "../db";
import { com } from "../lexicons";

async function loadAccount(did: string) {
  return pool.query("SELECT did, email FROM account WHERE did = $1", [did]);
}

export default function (server: Server, ctx: AppContext) {
  server.add(com.atproto.server.getSession, {
    auth: ctx.authVerifier.authorization({}),
    handler: async ({ auth }) => {
      return loadAccount(auth.credentials.did);
    },
  });
  server.add(com.atproto.server.deleteSession, {
    handler: async ({ auth }) => {
      await pool.query("DELETE FROM refresh_token WHERE did = $1", [auth.credentials.did]);
    },
  });
  registry.add("plain", { handler: () => pool.query("SELECT 1 FROM not_a_route") });
}
'''})
    assert names(site(inv, "FROM account")) == ["XRPC com.atproto.server.getSession"]
    assert names(site(inv, "DELETE FROM refresh_token")) == ["XRPC com.atproto.server.deleteSession"]
    assert not [o for o in site(inv, "FROM not_a_route")["origins"] if o["kind"] == "http"]


def test_many_classes_of_one_name_do_not_cost_the_square_of_their_number(tmp_path, monkeypatch):
    # every Django migration is `class Migration(migrations.Migration)`: the subclasses of "Migration" are all of them
    from codecop.discover import origins
    n = 120
    files = {"dcim/__init__.py": "", "dcim/models.py": DJ_MODELS, "dcim/generic.py": GENERIC, "dcim/views.py": NETBOX_VIEWS}
    for i in range(n):
        files[f"dcim/migrations/{i:04d}_step.py"] = (
            "from django.db import migrations\nfrom dcim.models import Region\n\n\n"
            f"class Migration(migrations.Migration):\n    rows = Region.objects.filter(name='m{i}')\n")
    calls = {"n": 0}
    real = origins.Python.views_using

    def counted(self, *a, **k):
        calls["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(origins.Python, "views_using", counted)
    inv = run(tmp_path, files)
    assert len([c for c in inv["call_sites"] if "migrations/" in c["file"]]) == n
    assert calls["n"] < 2 * n * n, calls["n"]              # one pass over the classes per site (it was n * n per site)
    assert names(site(inv, "dcim_region.name LIKE")) == ["GET Region"]       # and the view's class-level queryset is still traced
