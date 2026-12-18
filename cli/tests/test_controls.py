"""Committed configuration review, including exact preview replay."""
import json

import pytest

from codecop import prpreview, reviewmcp
from codecop.archmap import controls, control_review
from codecop.proofs import change, review
from test_prcli import checkout, remote  # noqa: F401


def commit(root, files):
    for filename, text in files.items():
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
    change.git(root, "add", ".")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "Settings")
    return change.sha_of(root, "HEAD")


def test_agent_explains_one_line_flag_change_and_publish_replays(remote):
    root, gh = remote
    flags = "const FEATURE_FLAGS = { allowEmail: false };"
    base = commit(root, {"flags.ts": flags, "login.ts": "if (FEATURE_FLAGS.allowEmail && credentials) showEmail();"})
    change.git(root, "branch", "-f", "main", base)
    change.git(root, "update-ref", "refs/remotes/origin/main", base)
    gh.base = base
    gh.head = commit(root, {"flags.ts": flags.replace("false", "true")})
    effect = "Email sign-in appears when credentials are available."
    note = dict(keys=["allowEmail"], effect=effect, at="login.ts:1")
    args = dict(base="main", controls=[note])
    data = reviewmcp.call(root, "preview_pr", args)
    assert not data["isError"], data
    result = data["structuredContent"]
    assert result["configuration"][0]["before"] == "off"
    assert result["body"].count(effect) == 1
    assert "off → on" in result["body"] and "login.ts#L1" in result["body"]
    assert "Configuration ·" not in result["body"]
    prpreview.publish(root, preview_id=result["preview_id"], draft=True)
    assert gh.body == result["body"]
    other = prpreview.preview(root, summary=effect, **args)
    assert other["body"].count(effect) == 1
    for bad in [dict(keys=["unknown"]), dict(at="login.ts:2"), dict(effect="<script>"), dict(at="../login.ts:1")]:
        with pytest.raises(ValueError):
            prpreview.preview(root, base="main", controls=[{**note, **bad}])


def test_redacted_defaults_unchanged_moves_and_parse_gaps(remote):
    root, _ = remote
    src = 'import os\nprint(os.getenv("ENDPOINT", "old.private"))\n'
    other = 'import os\nprint(os.getenv("WORKERS", 8))\n'
    base = commit(root, {"worker.py": src, "other.py": other, "broken.py": other})
    head = commit(root, {"worker.py": src.replace("old.", "new."), "other.py": None,
                         "moved.py": other, "broken.py": "os.getenv(\n",
                         "tests/test_env.py": 'os.getenv("TEST_ONLY")',
                         "settings.env": "PASSWORD=hidden", "guide.md": src})
    rows, skipped = controls.compare(root, base, head)
    assert skipped == 1 and [r["key"] for r in rows] == ["ENDPOINT"]
    assert "private" not in json.dumps(rows)
    doc = dict(change=dict(base=base, commit=head), _controls=rows)
    assert "default changed (values withheld)" in control_review.render(doc, "")


def test_grouped_review_and_scoped_deployment(remote):
    root, _ = remote
    compose = "services:\n  worker:\n    environment:\n      ACTIVE: ${ACTIVE:-true}\n"
    base = commit(root, {"compose.yaml": compose, "old.py": 'os.getenv("REGION")'})
    head = commit(root, {"compose.yaml": compose.replace("true", "false"),
                         "queue.py": 'os.getenv("QUEUE_BYTES", 100)\nos.getenv("QUEUE_COUNT", 10)\nos.getenv("REGION")'})
    doc = dict(items=[], change=dict(base=base, commit=head), _pr_base_tip=base)
    controls.collect(root, doc)
    effect = "Bounds the retry queue by size and count."
    group = dict(keys=["QUEUE_BYTES", "QUEUE_COUNT"], at="queue.py:1", effect=effect)
    control_review.annotate(root, doc, [group])
    output = review.render(doc, compact=True)
    lead, details = output.split("<details>", 1)
    assert f"codecop:rules:{base}:{head}" in lead
    assert "Compose worker" in lead and "on → off" in lead
    assert effect in lead and output.count(effect) == 1
    assert "QUEUE_BYTES" not in lead and "QUEUE_BYTES" in details and "QUEUE_COUNT" in details
    assert "New read of existing name" in details and "queue.py" not in details
    with pytest.raises(ValueError):
        control_review.annotate(root, doc, [dict(group, at="old.py:1")])
    with pytest.raises(ValueError):
        control_review.annotate(root, doc, [group, group])


def test_never_inspect_local_edits_or_report_moves(remote):
    root, _ = remote
    src = 'import os\nvalue = os.getenv("SIZE", 42)'
    base = commit(root, {"worker.py": src})
    head = commit(root, {"worker.py": None, "new.py": src})
    (root / "new.py").write_text('os.getenv("UNCOMMITTED")')
    assert controls.compare(root, base, head) == ([], 0)
    assert not control_review.render({"change": {}}, "")


def test_compact_lead_and_detailed_inventory_do_not_repeat_identical_defaults(remote):
    root, _ = remote
    src = 'enabled = env_flag("NOTIFY_ENABLED", False)\n'
    base = commit(root, {"a.py": src, "b.py": src})
    head = commit(root, {"a.py": src.replace("False", "True"), "b.py": src.replace("False", "True"),
                         "launcher.py": 'os.getenv("PATH")'})
    doc = dict(change=dict(base=base, commit=head))
    controls.collect(root, doc)
    output = control_review.render(doc, "acme/shop")
    assert output.split("<details>")[0].count("off → on") == 1
    assert "2 sites" in output and "a.py#L1" in output and "b.py#L1" in output
    assert "PATH" not in output
    compact = control_review.render(doc, "", compact=True)
    assert "sites" in compact and "details" not in compact


def test_many_controls_keep_inline_review_short():
    rows = [dict(kind="flag", key=f"feature{i}", before="off", after="on", service="",
                 before_at=f"src/{i}.js:1", after_at=f"src/{i}.js:1") for i in range(400)]
    doc = dict(change=dict(base="a" * 40, commit="b" * 40), _controls=rows)
    body = control_review.render(doc, "acme/shop")
    assert body.split("<details>")[0].count("off → on") == 2
    assert len(body) < 13000 and "omitted" in body and body.endswith("</details>")
