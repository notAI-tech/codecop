"""Small in-tree fixtures exercising the isolated test observer."""
import json
import sqlite3
import sys

import pytest

from codecop._test_sqlite import capture, _shape


def test_observer_preserves_binding_order():
    text, types = _shape("select ?2,?1,?2, -1.5e-2, X'cafE', 'x''y', 0xFE -- ignored", (True, b'value'))
    assert text.strip() == "select ?,?,?, -?, ?, ?, ?"
    assert types == ['bytes', 'int', 'bytes', 'float', 'bytes', 'str', 'int']
    assert _shape("select :b, :a, :b", dict(a=None, b=1.25)) == ("select ?, ?, ?", ['float', 'null', 'float'])


def test_observer_real_test_worker(tmp_path):
    source = tmp_path / 'src'
    source.mkdir()
    (source / 'observer_example.py').write_text('''import sqlite3.dbapi2 as db
def run():
    con = db.connect(':memory:')
    con.executescript('create table "t 2" (key int primary key, label text);')
    con.cursor().executemany('insert into "t 2" values (?, ?)', ((n, "private") for n in range(2)))
    try:
        con.execute("select * from missing")
    except db.OperationalError:
        pass
    return con.execute("""select label from "t 2" where key=:n and label='private'""", {"n":1}).fetchone()
def unused():
    return 0
''')
    (tmp_path / 'observer_case.py').write_text('''import unittest
from concurrent.futures import ThreadPoolExecutor
from observer_example import run
class TestRead(unittest.TestCase):
    def test_row(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(pool.submit(run).result(), ("private",))
    def test_other(self):
        self.fail()
''')
    before = sqlite3.connect
    sites = [dict(file="src/observer_example.py", line=n) for n in (5, 10, 12)]
    result = capture(tmp_path, ['observer_case.py::TestRead::test_row'], 'unittest', sites)
    assert sqlite3.connect is sqlite3.dbapi2.connect is before
    assert result['ok'] and 'private' not in json.dumps(result)
    assert result['schema'] == ['CREATE TABLE "t 2" (key int primary key, label text)']
    assert result['reached'] == sites[:2]
    add, read = result['statements']
    assert add['types'] == ['int', 'str']
    assert read['sql'] == 'select label from "t 2" where key=? and label=?'
    assert read['frames'] == [dict(file='src/observer_example.py', line=10, function='run')]


@pytest.mark.parametrize('ending', ['self.fail()', 'self.skipTest("skip")'])
def test_observer_bad_test_discards_attempts(tmp_path, ending):
    name = 'observer_bad_' + ending[5:9]
    (tmp_path / (name + '.py')).write_text(f'''import unittest, sqlite3
class TestRead(unittest.TestCase):
    def test_row(self):
        sqlite3.connect(':memory:').execute("select 42")
        {ending}
''')
    result = capture(tmp_path, [name + '.py::TestRead::test_row'], 'unittest')
    assert not result['ok'] and not result['statements']


def test_observer_pytest(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    (tmp_path / 'test_observer_pytest.py').write_text('''import pytest, sqlite3
@pytest.fixture
def db():
    return sqlite3.connect(':memory:')
def test_read(db):
    assert db.execute("select :v", {"v": "private"}).fetchone() == ("private",)
''')
    result = capture(tmp_path, ['test_observer_pytest.py::test_read'], 'pytest')
    assert result['ok']
    read, = result['statements']
    assert read['types'] == ['str']
    assert read['sql'] == 'select ?'


def test_ambiguous_double_quote_is_not_a_template():
    with pytest.raises(ValueError, match="ambiguous"):
        _shape('select "possible literal"', ())
    assert _shape('select "id" from "items"', (), {'id', 'items'}) == ('select "id" from "items"', [])


@pytest.mark.parametrize("branch, direct", [("return 3", [0]), ("assert False", [])])
def test_review_observes_only_the_case_and_assertion_that_failed(tmp_path, monkeypatch, branch, direct):
    from codecop._test_sqlite import review_test
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    old_trace = sys.gettrace()
    name = "order_observer_" + str(len(direct))
    test = f"test_{name}.py"
    (tmp_path / f"{name}.py").write_text(f"def cost(n):\n    if n == 3:\n        {branch}\n    return n * 2\n")
    (tmp_path / test).write_text(f"from {name} import cost\nimport pytest\n"
                                 "@pytest.mark.parametrize('n', [0,3])\ndef test_order(n):\n    assert cost(n) == 0\n")
    watch = [dict(file=f"{name}.py", line=i) for i in (3, 4)]
    try:
        result = review_test(tmp_path, test + "::test_order", "pytest",
                             dict(file=test, line=5, watch=watch, assertions=[5]))
    finally:
        sys.settrace(old_trace)
        sys.modules.pop(name, None)
        sys.modules.pop(f"test_{name}", None)
    assert result["assertion_failed"] and result["hits"] == [0, 1] and result["direct"] == direct
