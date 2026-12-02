"""Entry points of frameworks that register handlers in shapes the first rules did not read."""

from test_origins import names, run, site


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


