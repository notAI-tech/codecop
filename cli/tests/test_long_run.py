"""The Long run question (proofs/lostrun.py) and its limit readers (kinds/scale/limits.units): work that grows with its
input under a fixed time limit, kept only when it finishes. Small invented repositories; nothing of them is run."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codecop import proofs
from codecop.kinds.scale import limits as LIM
from codecop.proofs import brief, ci, expect as EX, rules


def repo(tmp: Path, base: dict, change: dict | None = None) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)

    def write(files):
        for p, t in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(t)

    def git(*a):
        subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    write(base)
    git("add", "-A")
    git("-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "base")
    write(change or {})
    return tmp


def units(tmp: Path, files: dict) -> dict:
    root = repo(tmp, files)
    return {(u["kind"], u["unit"]): u for u in LIM.units(root)}


@pytest.fixture(autouse=True)
def _rules_only(monkeypatch, tmp_path):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "off")
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path.parent / (tmp_path.name + "-state")))      # outside the repository


# ---- the limit readers, per source and language ---------------------------------------------------------------------------

def test_celery_temporal_rq_dramatiq_airflow_limits_in_python(tmp_path):
    got = units(tmp_path, {
        "app/tasks.py": "from celery import shared_task\n\n@shared_task(soft_time_limit=60 * 30, time_limit=3600)\ndef sync(org):\n    pass\n\n"
                        "@shared_task\ndef plain(org):\n    pass\n",
        "app/settings.py": "import os\nCELERY_TASK_TIME_LIMIT = int(os.getenv('WORKER_TIMEOUT', 1800))\n",
        "app/wf.py": "from datetime import timedelta\nfrom temporalio import workflow\nLIMIT = timedelta(hours=1)\n\n"
                     "class Wf:\n    async def run(self):\n        await workflow.execute_activity(score_all, start_to_close_timeout=LIMIT)\n"
                     "        await workflow.execute_activity('fetch-pages', schedule_to_close_timeout=timedelta(minutes=10))\n",
        "app/acts.py": "from temporalio import activity\n\n@activity.defn(name='fetch-pages')\nasync def fetch_pages(x):\n    pass\n",
        "app/jobs.py": "from rq.decorators import job\nimport dramatiq\n\n@job('low', timeout=7200)\ndef export_all(p):\n    pass\n\n"
                      "@dramatiq.actor(time_limit=600_000)\ndef crawl(site):\n    pass\n\ndef start(q):\n    q.enqueue(import_all, 1, job_timeout=900)\n"
                      "    q.enqueue(reindex, 2)\n",
        "app/conf.py": "RQ_DEFAULT_TIMEOUT = 300\n",
        "dags/d.py": "from datetime import timedelta\nt = PythonOperator(task_id='x', python_callable=load_rows, execution_timeout=timedelta(hours=2))\n"})
    assert got[("celery_task", "sync")]["seconds"] == 1800
    assert got[("celery_default", "plain")]["seconds"] == 1800 and got[("celery_default", "plain")]["file"] == "app/settings.py"
    assert got[("temporal_py", "score_all")]["seconds"] == 3600
    assert got[("temporal_py", "fetch_pages")]["seconds"] == 600        # the registered name maps to the function
    assert got[("rq_job", "export_all")]["seconds"] == 7200 and got[("rq_job", "import_all")]["seconds"] == 900
    assert got[("rq_default", "reindex")]["seconds"] == 300
    assert got[("dramatiq", "crawl")]["seconds"] == 600
    assert got[("airflow", "load_rows")]["seconds"] == 7200
    assert LIM.dur_words(3600) == "1 hour" and LIM.dur_words(1800) == "30 minute" and LIM.dur_words(45) == "45 s"


def test_queue_redelivery_route_and_code_timeouts(tmp_path):
    got = units(tmp_path, {
        "w/consumer.py": "from nats.js.api import ConsumerConfig\ncfg = ConsumerConfig(ack_wait=600)\n\n"
                         "async def handle(msg):\n    await run_all(msg)\n    await msg.ack()\n",
        "w/sqs.py": "def poll(sqs):\n    got = sqs.receive_message(QueueUrl='q', VisibilityTimeout=120)\n    return got\n",
        "w/batch.py": "import asyncio\n\nasync def evaluate(cases):\n    tasks = [run_case(c) for c in cases]\n"
                      "    return await asyncio.wait_for(asyncio.gather(*tasks), timeout=600)\n\n"
                      "async def one(x):\n    return await asyncio.wait_for(score_batch(x), timeout=900)\n\n"
                      "async def each(xs):\n    for x in xs:\n        await asyncio.wait_for(call_model(x), timeout=30)\n",
        "web/app/api/cron/route.ts": "export const maxDuration = 300;\nexport async function GET(req: Request) {\n  return run();\n}\n",
        "web/wf.ts": "const { syncAll, ping } = proxyActivities<typeof acts>({\n  startToCloseTimeout: '10 minutes',\n});\n",
        "svc/wf.go": "package svc\n\nimport \"time\"\n\nconst quickTimeout = 30 * time.Minute\n\nfunc Flow(ctx workflow.Context) error {\n"
                     "\tao := workflow.ActivityOptions{StartToCloseTimeout: quickTimeout}\n\tctx = workflow.WithActivityOptions(ctx, ao)\n"
                     "\treturn workflow.ExecuteActivity(ctx, a.ReadSources, 1).Get(ctx, nil)\n}\n\n"
                     "func Job(ctx context.Context, ids []string) error {\n\tc, cancel := context.WithTimeout(ctx, 2*time.Hour)\n"
                     "\tdefer cancel()\n\treturn syncAll(c, ids)\n}\n\n"
                     "func Each(ctx context.Context, ids []string) {\n\tfor _, id := range ids {\n"
                     "\t\tc, cancel := context.WithTimeout(ctx, time.Second)\n\t\tfetchOne(c, id)\n\t\tcancel()\n\t}\n}\n",
        "rs/src/lib.rs": "async fn go() {\n    let r = tokio::time::timeout(Duration::from_secs(120), run_batch(&items)).await;\n}\n"})
    assert got[("ack_wait", "handle")]["seconds"] == 600 and ("ack_wait", "run_all") not in got
    assert got[("visibility", "poll")]["seconds"] == 120
    assert got[("asyncio_wait_for", "evaluate")].get("batch") and got[("asyncio_wait_for", "score_batch")]["code"]
    assert ("asyncio_wait_for", "call_model") not in got        # a timeout per item of a loop: a limit on one call
    assert got[("max_duration", "GET")]["seconds"] == 300
    assert got[("temporal_ts", "syncAll")]["seconds"] == 600 and ("temporal_ts", "ping") in got
    assert got[("temporal_go", "ReadSources")]["seconds"] == 1800
    assert got[("go_ctx", "syncAll")]["seconds"] == 7200 and ("go_ctx", "fetchOne") not in got
    assert got[("tokio_timeout", "run_batch")]["seconds"] == 120


# ---- when the question fires, and when it does not ---------------------------------------------------------------------------

TASK_BASE = {"app/tasks.py": "from celery import shared_task\n\n@shared_task(soft_time_limit=3600)\ndef sync_accounts(org_id):\n    return 0\n",
             "app/store.py": "def save_all(rows):\n    pass\n"}
TASK_NEW = ("import httpx\nfrom celery import shared_task\n\nfrom app.store import save_all\n\n@shared_task(soft_time_limit=3600)\n"
            "def sync_accounts(org_id):\n    rows = load_accounts(org_id)\n    out = []\n    for acct in {over}:\n"
            "        r = httpx.post('https://crm.example/api', json={{'id': acct}}, timeout=20)\n        out.append(r.json())\n"
            "    save_all(out)\n    return len(out)\n\n\ndef load_accounts(org_id):\n    return []\n")


def long_runs(doc: dict) -> list[dict]:
    return [it for it in doc["items"] if it.get("check") == "long_run"]


def test_a_task_under_a_limit_that_loops_over_a_growing_set_is_asked_once(tmp_path):
    root = repo(tmp_path, TASK_BASE, {"app/tasks.py": TASK_NEW.format(over="rows")})
    doc = proofs.what_to_prove(root)
    got = long_runs(doc)
    assert len(got) == 1 and got[0]["where"] == "app/tasks.py:7"
    assert got[0]["what"].startswith("`sync_accounts` runs under a 1 hour limit (Celery task time limit, app/tasks.py:6) and keeps its "
                                     "results only when it finishes: at the limit the whole run is lost, and a retry starts from zero.")
    assert "loop over `rows` (app/tasks.py:10) makes a network call per item" in got[0]["what"]
    assert got[0]["detail"]["run"]["loop_at"] == "app/tasks.py:10" and got[0]["detail"]["form"]["keeps"]
    assert not got[0]["required"]       # not in the Required defaults
    # its two numbers are asked first among the missing expected values, at most 3 in all
    miss = [m["line"] for m in doc["expected"]["missing"]]
    assert len(miss) <= 3 and "how many items does one run of `sync_accounts` handle at most" in miss[0]
    assert "how long can one item take at most" in miss[1]


@pytest.mark.parametrize("why,base_extra,change", [
    ("a fixed list", {}, {"app/tasks.py": TASK_NEW.format(over="['a', 'b']")}),
    ("no slow work per item", {}, {"app/tasks.py": TASK_NEW.format(over="rows").replace("httpx.post('https://crm.example/api', json={'id': acct}, timeout=20)", "acct")}),
    ("the change does not touch the unit or its path", {"app/tasks.py": TASK_NEW.format(over="rows"), "app/other.py": "X = 1\n"},
     {"app/other.py": "X = 2\n"}),
])
def test_not_asked(tmp_path, why, base_extra, change):
    root = repo(tmp_path, {**TASK_BASE, **base_extra}, change)
    assert long_runs(proofs.what_to_prove(root)) == [], why


def test_a_timeout_around_one_call_is_not_a_limit_on_the_whole_job(tmp_path):
    # wait_for around a function whose loop is one call further down is a per-call limit: not asked; around a function
    # that holds the loop itself, it is
    base = {"app/run.py": "X = 1\n"}
    one = ("import asyncio\nimport httpx\n\nasync def outer(ids):\n    return await asyncio.wait_for(inner(ids), timeout=60)\n\n"
           "async def inner(ids):\n    return await deeper(ids)\n\nasync def deeper(ids):\n    out = []\n    for i in ids:\n"
           "        out.append(await httpx.AsyncClient().get(f'/x/{i}'))\n    return out\n")
    assert long_runs(proofs.what_to_prove(repo(tmp_path / "a", base, {"app/run.py": one}))) == []
    whole = one.replace("wait_for(inner(ids)", "wait_for(deeper(ids)")
    got = long_runs(proofs.what_to_prove(repo(tmp_path / "b", base, {"app/run.py": whole})))
    assert len(got) == 1 and "asyncio.wait_for" in got[0]["what"] and "1 minute" not in got[0]["what"] and "60 s limit" in got[0]["what"]


def test_a_temporal_activity_in_go(tmp_path):
    root = repo(tmp_path, {"wf/flow.go": "package wf\n\nimport \"time\"\n\nconst quick = 30 * time.Minute\n\n"
                                         "func Flow(ctx workflow.Context) error {\n\tao := workflow.ActivityOptions{StartToCloseTimeout: quick}\n"
                                         "\tctx = workflow.WithActivityOptions(ctx, ao)\n\treturn workflow.ExecuteActivity(ctx, ReadSources).Get(ctx, nil)\n}\n",
                           "wf/acts.go": "package wf\n\nfunc ReadSources(ctx context.Context) error {\n\treturn nil\n}\n"},
                {"wf/acts.go": "package wf\n\nfunc ReadSources(ctx context.Context, db *sql.DB, ids []string) ([]Row, error) {\n"
                               "\tvar out []Row\n\tfor _, id := range ids {\n\t\trows, err := db.QueryContext(ctx, \"SELECT * FROM src WHERE id = $1\", id)\n"
                               "\t\tif err != nil {\n\t\t\treturn nil, err\n\t\t}\n\t\tout = append(out, scan(rows))\n\t}\n\treturn out, nil\n}\n"})
    got = long_runs(proofs.what_to_prove(root))
    assert len(got) == 1 and "30 minute limit (Temporal activity timeout, wf/flow.go:10)" in got[0]["what"]
    assert "makes a database call per item" in got[0]["what"]


def test_the_caller_s_wait_shorter_than_the_work(tmp_path):
    base = {"app/tasks.py": TASK_NEW.format(over="rows"), "app/store.py": "def save_all(rows):\n    pass\n", "app/api.py": "X = 1\n"}
    root = repo(tmp_path, base, {"app/api.py": "from app.tasks import sync_accounts\n\ndef view(req):\n"
                                               "    res = sync_accounts.delay(req.org)\n    return res.get(timeout=30)\n"})
    got = long_runs(proofs.what_to_prove(root))
    assert len(got) == 1 and got[0]["where"] == "app/api.py:5"
    assert got[0]["what"].startswith("This waits at most 30 s (app/api.py:5) for `sync_accounts`") and "which runs under its own 1 hour limit" in got[0]["what"]


# ---- the answer, the two numbers, limit vs load, the comment -------------------------------------------------------------------

def test_the_answer_is_one_of_the_choices():
    ok = rules.answer_of("long_run", {"keeps": "Saves each item", "at": "app/tasks.py:12", "worst_case": "not known"})
    assert ok["keeps"] == "saves each item"
    with pytest.raises(ValueError, match="keeps` is one of"):
        rules.answer_of("long_run", {"keeps": "it is fine", "at": "app/tasks.py:12", "worst_case": "not known"})
    with pytest.raises(ValueError, match="file:line"):
        rules.answer_of("long_run", {"keeps": "resumes", "at": "somewhere", "worst_case": "not known"})
    assert "saves each item | resumes" in rules.answer_call("k_x", "check", rules.FORMS["long_run"])


def _note(root: Path, lines: list[str]) -> None:
    from types import SimpleNamespace
    from codecop import mcptools
    server = SimpleNamespace(stage=None, remote=None, root=root, settings={}, client="test")
    got = mcptools.call(server, "note", {"kind": "expect", "item": "sync_accounts", "item_kind": "job", "path": "app/tasks.py#sync_accounts",
                                         "expected": lines, "source": "user"})
    assert got["isError"] is False, got


def test_both_numbers_under_the_limit_close_the_question_over_it_reads_problem_found(tmp_path):
    root = repo(tmp_path, TASK_BASE, {"app/tasks.py": TASK_NEW.format(over="rows")})
    _note(root, ["items per run: 4,000"])
    doc = proofs.what_to_prove(root)
    it = long_runs(doc)[0]
    assert it["words"] == "No proof yet" and "load" not in it["detail"]           # one number: still asked
    assert any("how long can one item take" in m["line"] for m in doc["expected"]["missing"])
    assert not any("how many items does one run" in m["line"] for m in doc["expected"]["missing"])
    _note(root, ["items per run: 4,000", "time per item: 2 s each"])
    it = long_runs(proofs.what_to_prove(root))[0]
    assert it["words"] == "Problem found" and it["proof"][0]["result"] == ("4,000 items × 2 s each, one after another ≈ 2.2 h, against a "
                                                                           "1 h time limit (app/tasks.py:6): over it")
    s = ci.judge([it])
    lines = brief.person_lines(s)
    assert len(lines) == 1 and lines[0].startswith("- **Problem found** · Long run `sync_accounts` `app/tasks.py:7` · 4,000 items × 2 s each")
    assert "2.2 h, against a 1 h time limit" in lines[0]
    _note(root, ["items per run: 400", "time per item: 2 s each"])
    it = long_runs(proofs.what_to_prove(root))[0]
    assert it["words"] == "Shown" and it["counted"] == "done" and "800 s" not in it["proof"][0]["result"]
    assert it["proof"][0]["result"].endswith("4.5× room")
    assert brief.person_lines(ci.judge([it])) == []        # nothing on the pull request unless the numbers cross the limit


def test_an_answer_after_the_numbers_stands_over_codecop_s_arithmetic(tmp_path):
    root = repo(tmp_path, TASK_BASE, {"app/tasks.py": TASK_NEW.format(over="rows")})
    _note(root, ["items per run: 4,000", "time per item: 2 s each"])
    it = long_runs(proofs.what_to_prove(root))[0]
    got = proofs.prove(root, it["id"], answer={"keeps": "stops before the limit", "at": "app/tasks.py:10", "worst_case": "4,000 x 2 s = 2.2 h"},
                       found="fixed", because="stops at 50 minutes and saves what is done")
    assert got["recorded"], got
    it = long_runs(proofs.what_to_prove(root))[0]
    assert it["words"] == "Claimed"


def test_the_load_line_and_hours():
    assert rules.ms_words(2.2 * 3600 * 1000) == "2.2 h" and rules.ms_words(3600 * 1000) == "1 h"
    got = rules.run_closed({"items": 4000, "each_ms": 2000, "at_once": 8}, 3600, "a.py:1")
    assert got["status"] == "shown" and "8 at once" in got["result"]
    assert rules.run_closed({"items": 4000}, 3600) is None


def test_an_abstract_method_s_overrides_do_the_per_item_work(tmp_path):
    # `self.save_one(x)` on a base class whose own method does nothing: the subclasses' overrides send the request, and an
    # override the change edits is part of the job
    base = {"app/base.py": "from rq.decorators import job\n\nclass Exporter:\n    def save_one(self, item):\n        raise NotImplementedError\n\n"
                           "    def save_all(self, items):\n        done = []\n        for item in items:\n            done.append(self.save_one(item))\n"
                           "        return done\n\n\n@job('low', timeout=3600)\ndef export_all(exporter, items):\n    exporter.save_all(items)\n",
            "app/s3.py": "from app.base import Exporter\n\nclass S3(Exporter):\n    def save_one(self, item):\n        return 1\n",
            "app/gcs.py": "from app.base import Exporter\n\nclass Gcs(Exporter):\n    def save_one(self, item):\n        return 2\n"}
    root = repo(tmp_path, base, {"app/s3.py": "from app.base import Exporter\n\nclass S3(Exporter):\n    def save_one(self, item):\n"
                                              "        return self.client.put_object(Bucket='b', Key=str(item))\n"})
    got = long_runs(proofs.what_to_prove(root))
    assert len(got) == 1 and got[0]["detail"]["run"]["unit"] == "export_all" and "makes a storage call per item" in got[0]["what"]


def test_a_paging_loop_that_holds_its_pages(tmp_path):
    root = repo(tmp_path, {"app/acts.py": "X = 1\n", "app/wf.py": "from datetime import timedelta\nfrom temporalio import workflow\n\n"
                           "class Wf:\n    async def run(self):\n        await workflow.execute_activity(summarize_all, start_to_close_timeout=timedelta(minutes=30))\n"},
                {"app/acts.py": "async def summarize_all(client, day):\n    pages = {}\n    cursor = None\n    while True:\n"
                                "        page = await client.fetch_page(day, cursor=cursor)\n        pages[page.id] = page\n"
                                "        cursor = page.next\n        if not cursor:\n            break\n    return summarize(pages)\n"})
    got = long_runs(proofs.what_to_prove(root))
    assert len(got) == 1 and "30 minute limit (Temporal activity timeout, app/wf.py:6)" in got[0]["what"]
    assert "Its paging loop (app/acts.py:4) makes a network call per page" in got[0]["what"] and got[0]["detail"]["run"]["held"] == "pages"


def test_context_asks_the_two_numbers_once_the_list_raised_the_question(tmp_path):
    from types import SimpleNamespace
    from codecop import mcptools
    root = repo(tmp_path, TASK_BASE, {"app/tasks.py": TASK_NEW.format(over="rows")})
    server = SimpleNamespace(stage=None, remote=None, root=root, settings={}, client="test")
    proofs.what_to_prove(root)
    text = mcptools.call(server, "context", {"files": ["app/tasks.py"]})["content"][0]["text"]
    assert "`sync_accounts` (app/tasks.py:7) runs under a 1 hour limit (app/tasks.py:6). Ask your user: how many items does one run" in text
    assert "how long can one item take at most, with retries?" in text


def test_a_loop_that_holds_nothing_until_it_ends_is_not_asked_by_default(tmp_path):
    # each reply is sent on as it comes (nothing collected for after the loop): asked only with [prove] long_run_held = false
    change = {"app/tasks.py": TASK_NEW.format(over="rows").replace("        out.append(r.json())\n", "        save_all([r.json()])\n")}
    root = repo(tmp_path / "a", TASK_BASE, change)
    assert long_runs(proofs.what_to_prove(root)) == []
    root = repo(tmp_path / "b", TASK_BASE, {**change, "codecop.toml": "[prove]\nlong_run_held = false\n"})
    assert len(long_runs(proofs.what_to_prove(root))) == 1
