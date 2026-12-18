"""Replay comparisons against committed Git blobs. No project execution."""
import json
import pytest

from codecop.archmap import change, product
from test_logic_change import ORDERS2, git, repo


def compare(root, doc=None, previous=(), **kwargs):
    return product.analyze(root, change.rev(root, "HEAD^"), change.rev(root, "HEAD"), doc or {}, previous, **kwargs)


def test_two_functions_same_hunk_and_small_numeric_change(tmp_path):
    root = repo(tmp_path, {"orders.py": "def cost(n): return n * 3\ndef tax(n): return n * 4\n"},
                {"orders.py": "def cost(n): return n * 2\ndef tax(n): return n * 5\n"})
    rows = compare(root)
    assert [(r["rule"], r["after_at"]) for r in rows] == [("Cost", ["orders.py:1"]), ("Tax", ["orders.py:2"])]
    assert all(r["source"] == "candidate" and not r["before"] and not r["after"] for r in rows)


def test_dictionary_limits_retain_previous_anchor_and_docstrings_are_not_decisions(tmp_path):
    original = '"""Call configure() here."""\nSETTINGS = {\n    "threads": requested,\n}\n'
    updated = original.replace("configure()", "limit()").replace("requested,", "min(requested, 4),")
    root = repo(tmp_path, {"reports.py": updated}, {"reports.py": original})
    row, = compare(root)
    assert row["source"] == "candidate" and row["before_at"] == row["after_at"] == ["reports.py:3"]


def test_operator_and_unrelated_change_same_file(tmp_path):
    root = repo(tmp_path, {"app/orders.py": "def cost(n): return n + 3\n\ndef tax(n): return n * 4\n"},
                {"app/orders.py": "def cost(n): return n * 3\n\ndef tax(n): return n * 2\n"})
    cost, tax = compare(root)
    assert (cost["before"], cost["after"], cost["area"]) == ("Multiplication", "Addition", "Orders")
    assert tax["source"] == "candidate" and tax["after_at"] == ["app/orders.py:3"]
    saved = dict(cost, after="Outdated prose", area="Purchases", tests=["tests/test_orders.py::test_price"])
    again, other = compare(root, previous=[saved])
    assert again["area"] == "Purchases" and again["tests"] == saved["tests"]
    assert again["after"] == "Addition" and not other["tests"]


def test_distinct_operators_in_same_function_are_ambiguous(tmp_path):
    code = "def cost(n):\n    if n * 2:\n        print(n)\n    return n * 3\n"
    root = repo(tmp_path, {"price.py": code.replace("*", "+")}, {"price.py": code})
    assert [r["source"] for r in compare(root)] == ["candidate"]


def test_caller_context_from_existing_graph_and_clean_revision(tmp_path, monkeypatch):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    logic = change.compute(root, "HEAD^", "HEAD", use_model=False)
    monkeypatch.setattr(change, "compute", lambda *a, **kw: pytest.fail("duplicate compute"))
    rows = compare(root, logic=logic)
    assert any("app/routes.py" in r["paths"] and any("/orders" in s for s in r["entries"]) for r in rows)
    with pytest.raises(ValueError):
        compare(root, logic=dict(logic, dirty=True))
    assert not compare(root, {"change": {"dirty": True}}, logic=logic)


def test_settings_preserve_identity_but_recompute_gate(tmp_path):
    path = "components/deployment-management/UtilitySettingsRow.tsx"
    before = '''const UtilitySettingsRow = () => {
  return <SettingRow description={stored.autoUpdate ? "Active" : "Inactive"}>
    <VersionPicker disabled={!canEdit || pending || stored.autoUpdate} />
  </SettingRow>;
};'''
    switch = '''<Switch checked={stored.autoUpdate}
            onCheckedChange={autoUpdate => save({ autoUpdate })} />
    '''
    root = repo(tmp_path, {path: before}, {"README.md": "Guide"})
    gate = next(r for r in compare(root) if r["source"] == "parsed")
    (root / path).write_text(before.replace("<VersionPicker", switch + "<VersionPicker"))
    git(root, "commit", "-qam", "Permit changing automatic updates")
    changed = next(r for r in compare(root, previous=[gate]) if r["source"] == "parsed")
    assert changed["area"] == "Deployment management" and changed["id"] == gate["id"]
    assert "switch" not in changed["before"] and "switch" in changed["after"]
    assert changed["before_at"] == [path + ":3"] and changed["after_at"] == [path + ":3", path + ":5"]
    assert "Active" not in json.dumps(changed)


def test_alias_toggle_does_not_export_attributes_or_assume_backend(tmp_path):
    src = '''const SearchRow = () => {
    const checked = settings.localSearchEnabled;
    return <Switch aria-label="private value" checked={checked} onCheckedChange={save} />
};'''
    root = repo(tmp_path, {"search.tsx": src}, {"docs.md": "Read me"})
    rows = compare(root)
    row = next(r for r in rows if r["source"] == "parsed")
    assert "local search" in row["after"] and not row["before"]
    assert "private value" not in json.dumps(rows)


def test_low_signal_and_secret_safety(tmp_path):
    root = repo(tmp_path, {"orders.py": "# return changes\n", "tests/test_orders.py": "def test_add(): assert add()\n",
                           "generated/types.ts": "export function example() { return false; }"},
                {"orders.py": "# comment\n"})
    assert not compare(root)
    notes = [{"before_at": [], "after_at": ["orders.py:1"], "after": "token=abc"}]
    assert not compare(root, {"behavior": notes})


def test_control_and_ui_candidates(tmp_path):
    root = repo(tmp_path, {"flags.ts": "const FEATURE_FLAGS = { isLive: true };",
                           "cards.tsx": "const Cart = () => <Metric />;"}, {"README.md": "Read"})
    doc = {"_controls": [{"kind": "flag", "key": "isLive", "before": "off", "after": "on",
                          "before_at": "", "after_at": "flags.ts:1"}],
           "ui_changes": {"elements": [{"file": "cards.tsx", "component": "Cart", "kind": "metric",
                                        "line": 1, "id": "cart", "status": "added", "label": "private value"}]}}
    control, ui = compare(root, doc)
    assert control["source"] == "control" and control["control_keys"] == ["isLive"]
    assert ui["source"] == "candidate" and "private value" not in json.dumps(ui)


def test_current_architecture_area_and_ambiguous_history(tmp_path, monkeypatch):
    from codecop.archmap.model import Map
    root = repo(tmp_path, {"app/orders.py": "def cost(n): return n * 3\n"},
                {"app/orders.py": "def cost(n): return n * 2\n"})
    model = Map("shop", change.rev(root, "HEAD^"))
    eid = "entry:shop/orders"
    model.add({"type": "entry", "id": eid, "at": "app/orders.py:1"})
    model.product["areas"] = {"areas": [{"id": "area:shop/1", "name": "Checkout", "entries": [eid]}]}
    path = tmp_path / "archmap.json"
    model.save(path)
    monkeypatch.setattr(change, "map_file", lambda root: path)
    row, = compare(root)
    assert (row["area_id"], row["area"]) == ("area:shop/1", "Checkout")
    model.commit = "stale"
    model.save(path)
    assert compare(root)[0]["area"] == "Orders"
    previous = [dict(row, id="different")]
    assert compare(root, previous=previous)[0]["area"] == "Checkout"
    previous.append(dict(row, id="another", area="Billing"))
    assert compare(root, previous=previous)[0]["area"] == "Orders"


def test_reaffirm_requires_same_reparsed_setting(tmp_path):
    path = "accounts.tsx"
    component = "const Accounts = () => <Switch checked={policy.enabled} onChange={save} />;\n"
    root = repo(tmp_path, {path: component}, {"README.md": "Read"})
    rows = compare(root)
    (root / path).write_text("// shift lines\n" + component)
    git(root, "commit", "-qam", "Move code")
    base, head = change.rev(root, "HEAD^"), change.rev(root, "HEAD")
    refreshed, = product.reaffirm(root, base, head, rows)
    assert refreshed["after_at"] == ["accounts.tsx:2"]
    assert refreshed["id"] == rows[0]["id"] and not compare(root, previous=rows)
    (root / path).write_text("const Accounts = () => null;\n")
    git(root, "commit", "-qam", "Remove switch")
    assert not product.reaffirm(root, head, change.rev(root, "HEAD"), [refreshed])


def test_reordering_controls_and_conditional_gates(tmp_path):
    picker = "<VersionPicker disabled={stored.autoUpdate || pending} />"
    toggle = "<Switch checked={stored.autoUpdate} onCheckedChange={save} />"
    src = "const Updates = () => <>\n%s\n%s\n</>;"
    path = "policy.tsx"
    root = repo(tmp_path, {path: src % (toggle, picker)}, {path: src % (picker, toggle)})
    assert not [r for r in compare(root) if r["source"] == "parsed"]
    (root / path).write_text(src % (toggle, picker.replace("||", "&&")))
    git(root, "commit", "-qam", "Conditional")
    row = next(r for r in compare(root) if r["source"] == "parsed")
    assert "disables" in row["before"] and "disables" not in row["after"]
