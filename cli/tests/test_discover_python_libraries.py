"""Python ORM and builder libraries: Peewee calls and Django model choice fields (`queryset=` handed to a form/filter field)."""

from pathlib import Path

from codecop.discover import discover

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
