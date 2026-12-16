"""The finders' shared contracts: a stored answer is keyed by class, place fingerprint and question version, so nothing is
asked (paid) twice; a line move keeps the key, an edit of the function changes it; the budget kind and its part."""

from __future__ import annotations

from codecop import budget, finders
from codecop.finders import ask


class _Runner:
    def __init__(self):
        self.calls = 0

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None):
        self.calls += 1
        n = prompt.count("\n- P")
        return type("R", (), {"output": {"answers": [{"id": f"P{i}", "raise": i == 1, "scenario": "s", "sure": "high"}
                                                    for i in range(1, n + 1)]}, "cost_usd": 0.1, "model": "m"})()


SRC = 'def pay(db, order):\n    with db.transaction():\n        order.total = 3\n        stripe.Charge.create(amount=1)\n'


def test_lost_update_keeps_nested_handlers_separate(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "routes.py").write_text("""\
def routes(store):
    async def read(key):
        item = store.get(key)
        return item

    async def create(data):
        item = await build(data)
        store.put(item)
        return item.name

    async def modify(key):
        item = store.get(key)
        store.update(name=item.name + "!")
""")
    places = finders.run(root, tmp_path / "out")["places"]
    assert [p["function"] for p in places if p["class"] == "lost_update"] == ["modify"]


def test_stored_answers_are_reused_until_the_function_changes(tmp_path, monkeypatch):
    root, out = tmp_path / "repo", tmp_path / "out"
    (root / "app").mkdir(parents=True)
    (root / "app" / "pay.py").write_text(SRC)
    places = finders.run(root, out)["places"]
    assert places and all(p["class"] == "side_effect_tx" for p in places)
    st = {**ask.SETTINGS, "parallel": 1}
    r = _Runner()
    ask.ask(root, out, r, places, st)
    assert r.calls == 1 and ask.coverage(out, places)["total"]["asked"] == len(places) and ask.leads(out)
    ask.ask(root, out, r, places, st)               # nothing new: nothing asked
    (root / "app" / "pay.py").write_text("\n\n" + SRC)  # a line move keeps the fingerprint
    moved = finders.run(root, out)["places"]
    assert [ask.key(p) for p in moved] == [ask.key(p) for p in places] and not ask.todo(out, moved, st)
    (root / "app" / "pay.py").write_text(SRC.replace("amount=1", "amount=2"))     # an edit asks again
    edited = finders.run(root, out)["places"]
    assert ask.todo(out, edited, st) and r.calls == 1
    assert budget.STEP_OF["finder_ask"] == "finder_ask" and ask.queue_items(out, edited, st)[0]["units"] == 1
    # a pull request asks only places in a function with changed lines; the rest is counted as outside the change
    import json
    (out / "hunt_scope.json").write_text(json.dumps({"places": {"app/other.py": [[1, 9, "has changed lines", "f"]]}, "code_places": 1}))
    assert not ask.todo(out, edited, st) and not ask.queue_items(out, edited, st)
    assert ask.coverage(out, edited)["not_asked_why"] == {"pr_scope": len(edited)}
    (out / "hunt_scope.json").write_text(json.dumps({"places": {"app/pay.py": [[1, 4, "has changed lines", "pay"]]}, "code_places": 1}))
    assert ask.todo(out, edited, st)
    # an area step asks only its area's places; an item knows its area (sizeplan.item_area)
    (out / "hunt_scope.json").unlink()
    items = ask.queue_items(out, edited, st, {"app/pay.py": 2})
    from codecop import sizeplan
    assert [sizeplan.item_area(i, ({}, {}, {})) for i in items] == [2]
    # money: a question batch (about $0.13) is started with its own size left, not refused for want of min_call_usd
    run = budget.Run(tmp_path / "run", 1.0, settings=budget.agent_settings({"min_call_usd": 0.5}), billing="plan")
    assert budget.call_floor(run, "finder_ask") < 0.5 and budget.call_floor(run, "rank") == 0.5
    assert budget.call_floor(run, "census") < 0.5       # a census chunk (cents) is not refused for want of min_call_usd
    from codecop.archmap import entrylines
    for name in ("KINDS", "STEP_OF", "KIND_LABEL", "NEXT_STEP", "ITEMS_PER_CALL", "STEP_COST", "SIZED_STEPS"):
        monkeypatch.setattr(budget, name, type(getattr(budget, name))(getattr(budget, name)))
    entrylines.register()       # the map's small steps (registered on copies: other tests see the registry as it was)
    # a map call (cents) starts with its own estimate plus a turn: a $0.50 map is not stopped after its first call
    assert budget.call_floor(run, "arch_entry_line", (0.03, 0.12)) == 0.27 and budget.call_floor(run, "arch_entry_line") == 0.5


def test_django_model_increment_needs_a_save_of_that_field(tmp_path):
    (tmp_path / "models.py").write_text("""\
from django.db import models

class Visit(models.Model):
    hits = models.PositiveIntegerField(default=0)

    def increment(self):
        self.hits += 1
        self.save()

    def other_field(self):
        self.hits += 1
        self.save(update_fields=["modified"])

    def atomic(self):
        self.hits = models.F("hits") + 1
        self.save(update_fields=["hits"])

    def replaced_before_save(self):
        self.hits += 1
        self.hits = models.F("hits") + 1
        self.save()

    def guarded(self):
        Visit.objects.select_for_update().get(pk=self.pk)
        self.hits += 1
        self.save()

class Local:
    def increment_local(self):
        self.hits += 1
        self.save()
""")
    doc = finders.run(tmp_path, only=["lost_update"], save=False)
    assert not doc["errors"]
    assert [p["function"] for p in doc["places"]] == ["increment"]


def test_admin_display_requires_a_specific_unloaded_relation(tmp_path):
    (tmp_path / "admin.py").write_text("""\
class Unrelated(models.Model):
    def __str__(self):
        return self.owner.name

class Plain(admin.ModelAdmin):
    list_display = ("id", "name")

class Votes(admin.ModelAdmin[Vote]):
    list_display = ("question_preview", "time")
    search_fields = ("question__title",)

    def question_preview(self, obj: Vote) -> str:
        return str(obj.question)

class Loaded(admin.ModelAdmin[Vote]):
    list_display = ("question_preview", "time")
    list_select_related = ("question",)

    def question_preview(self, obj: Vote) -> str:
        return obj.question.title

@admin.register(Unrelated)
class OwnRows(admin.ModelAdmin):
    list_display = ("__str__",)

class Eager(admin.ModelAdmin):
    list_display = ("team__name",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("team")

class Partial(admin.ModelAdmin):
    list_display = ("team",)
    list_select_related = ("author",)

    def team(self, row):
        return row.team.name
""")
    doc = finders.run(tmp_path, only=["per_row_display"], save=False)
    assert not doc["errors"]
    assert [p["function"] for p in doc["places"]] == ["Votes", "OwnRows", "Partial"]


def test_admin_automatic_join_applies_only_to_required_foreign_keys(tmp_path):
    (tmp_path / "models.py").write_text("""\
class Ballot(models.Model):
    voter = models.ForeignKey(Voter, on_delete=models.CASCADE)
    election = models.ForeignKey(Election, on_delete=models.CASCADE)
    district = models.ForeignKey(District, null=True, on_delete=models.SET_NULL)
""")
    (tmp_path / "admin.py").write_text("""\
class Ballots(admin.ModelAdmin[Ballot]):
    list_display = ("voter", "election__name")

class ByDistrict(admin.ModelAdmin[Ballot]):
    list_display = ("voter", "district__name")

class WithoutDirectRelation(admin.ModelAdmin[Ballot]):
    list_display = ("election__name",)
""")
    doc = finders.run(tmp_path, only=["per_row_display"], save=False)
    assert not doc["errors"]
    assert [p["function"] for p in doc["places"]] == ["ByDistrict", "WithoutDirectRelation"]


def test_serializer_checks_typed_row_queries_but_skips_detail_only_and_dictionary_getters(tmp_path):
    (tmp_path / "serializers.py").write_text("""\
from rest_framework import serializers

class OtherView:
    def get_items(self, team):
        return team.items.all()

class ReportSerializer(serializers.ModelSerializer):
    def get_labels(self, report):
        return report.labels.all()

class TeamSerializer(serializers.ModelSerializer):
    def get_access(self, team: Team) -> str:
        member = Member.objects.filter(
            team=team, user=self.context["request"].user
        ).first()
        return member.role

    def get_title(self, team):
        return team.metadata.get("title")
""")
    views = tmp_path / "views.py"
    views.write_text("""\
class Report(generics.RetrieveUpdateAPIView):
    serializer_class = ReportSerializer
""")
    doc = finders.run(tmp_path, only=["per_row_display"], save=False)
    assert not doc["errors"]
    assert [p["function"] for p in doc["places"]] == ["get_access"]
    views.write_text(views.read_text() + "\nclass Reports(generics.ListAPIView):\n    serializer_class = ReportSerializer\n")
    doc = finders.run(tmp_path, only=["per_row_display"], save=False)
    assert [p["function"] for p in doc["places"]] == ["get_labels", "get_access"]


def test_related_aggregate_must_reach_saved_model_field(tmp_path):
    (tmp_path / "models.py").write_text("""from django.db import models
from django.db.models import Sum
class Invoice(models.Model):
    total = models.IntegerField()
    def compute(self):
        result = self.entries.aggregate(amount=Sum("value"))
        self.total = result.get("amount") or 0
        self.save(update_fields=["total"])
    def unrelated(self):
        result = self.entries.aggregate(amount=Sum("value"))
        self.total = result["amount"]
        self.save(update_fields=["date"])
    def overwritten(self):
        result = self.entries.aggregate(amount=Sum("value"))
        self.total = result["amount"]
        self.total = 0
        self.save()
    def replaced(self):
        result = self.entries.aggregate(amount=Sum("value"))
        result = other()
        self.total = result["amount"]
        self.save()
    def locked(self):
        Invoice.objects.select_for_update().get(pk=self.pk)
        result = self.entries.aggregate(amount=Sum("value"))
        self.total = result["amount"]
        self.save()
""")
    doc = finders.run(tmp_path, only=["lost_update"], save=False)
    assert not doc["errors"]
    assert [p["function"] for p in doc["places"]] == ["compute"]
