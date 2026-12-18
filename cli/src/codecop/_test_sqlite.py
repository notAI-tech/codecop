"""Sandbox-only observation of selected Python tests. No CodeCop dependencies."""
import importlib
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import unittest


# Do not expand bound arguments via SQLite's trace callback. It also repeats
# statements on trigger entry. Quoted identifiers must survive normalization.
_TOKEN = re.compile(
    r'''"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|--[^\n]*|/\*.*?(?:\*/|$)'''
    r"""|[xX]?'(?:''|[^'])*'|\?\d*|[:@$]\w+"""
    r"""|(?<!\w)(?:0[xX][\da-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)""",
    re.S,
)


def _shape(sql, params, identifiers=()):
    types = []
    names = {}
    slot = 0

    def replace(match):
        nonlocal slot
        token = match[0]
        if token.startswith(('--', '/*')):
            return ' '
        first = token[0]
        # SQLite may interpret an unknown double-quoted name as a string.
        if first == '"' and token[1:-1].replace('""', '"').casefold() not in identifiers:
            raise ValueError('ambiguous quoted name')
        if first in '"`[':
            return token
        if first in '?:@$':
            if first == '?':
                index = int(token[1:]) if token[1:] else slot + 1
            else:
                index = names.setdefault(token, slot + 1)
            slot = max(slot, index)
            value = params[token[1:]] if isinstance(params, dict) else params[index - 1]
            kind = {int: 'int', bool: 'int', float: 'float', str: 'str', bytes: 'bytes',
                    bytearray: 'bytes', memoryview: 'bytes', type(None): 'null'}[type(value)]
        elif first == "'":
            kind = 'str'
        elif first in 'xX':
            kind = 'bytes'
        else:
            kind = 'float' if not token.lower().startswith('0x') and re.search('[.eE]', token) else 'int'
        types.append(kind)
        return '?'

    return _TOKEN.sub(replace, sql), types


def _frames(prefix):
    frames = []
    frame = sys._getframe(1)
    while frame and len(frames) < 8:
        name = frame.f_code.co_filename
        if name.startswith(prefix) and name != __file__:
            frames.append(dict(file=name[len(prefix):], line=frame.f_lineno, function=frame.f_code.co_name))
        frame = frame.f_back
    return frames


def _observe(prefix, statements, schema, origins):
    connect = sqlite3.connect
    seen = set()
    identifiers = set()

    def tables(db):
        # Avoid invoking application-specific row factories on diagnostic reads.
        rows = sqlite3.Connection.cursor(db)
        rows.row_factory = None
        rows.execute("SELECT name, sql FROM sqlite_master WHERE type='table' LIMIT 64")
        for name, ddl in rows:
            if len(schema) >= 64:
                break
            if not ddl or len(ddl) > 4096 or any(c in ddl for c in ("'", "--", "/*")):
                continue
            if ddl not in schema:
                identifiers.add(name.casefold())
                columns = sqlite3.Connection.cursor(db)
                columns.row_factory = None
                columns.execute("SELECT name FROM pragma_table_info(?)", (name,))
                identifiers.update(col.casefold() for (col,) in columns)
                schema.add(ddl)

    def record(db, sql, params):
        # No diagnostic failure should change whether a test passes.
        try:
            if len(sql) > 4096:
                return
            if re.match(r'\s*(CREATE|ALTER)\b', sql, re.I):
                tables(db)
                return
            if len(statements) >= 128 or not re.match(r'\s*(SELECT|WITH|REPLACE|INSERT|UPDATE|DELETE)\b', sql, re.I):
                return
            query, types = _shape(sql, params, identifiers)
            frames = _frames(prefix)
            origin = origins.get(id(sql))
            if origin and origin[0] is sql:
                frames.append(origin[1])
            key = (query, tuple(types), tuple((f["file"], f["line"]) for f in frames))
            if frames and len(types) <= 128 and key not in seen:
                seen.add(key)
                statements.append(dict(sql=query, types=types, frames=frames))
        except Exception:
            pass

    class Trace:
        def execute(self, sql, parameters=(), /):
            result = super().execute(sql, parameters)
            record(result.connection, sql, parameters)
            return result

        def executemany(self, sql, parameters, /):
            first = []

            def rows():
                for row in parameters:
                    if not first:
                        first.append(row)
                    yield row

            result = super().executemany(sql, rows())
            if first:
                record(result.connection, sql, first[0])
            return result

        def executescript(self, sql_script, /):
            result = super().executescript(sql_script)
            record(result.connection, 'CREATE', ())
            return result

    class Cursor(Trace, sqlite3.Cursor):
        pass

    class Connection(Trace, sqlite3.Connection):
        def cursor(self, factory=Cursor):
            return super().cursor(factory)

    def traced(*args, **kwargs):
        if len(args) < 6:
            kwargs.setdefault('factory', Connection)
        return connect(*args, **kwargs)

    return traced


def _run(root, selectors, runner, *, review=None):
    suite = unittest.TestSuite()
    for selector in selectors:
        path, *parts = selector.split('::')
        test = (root / path).resolve()
        if (not test.is_relative_to(root) or test.suffix != '.py' or not test.is_file()
                or path.startswith('-') or not 1 <= len(parts) <= 2 or not all(x.isidentifier() for x in parts)):
            return False
        if runner == 'unittest':
            base = test.parent
            while base != root and (base / '__init__.py').is_file():
                base = base.parent
            sys.path.insert(0, str(base))
            module = importlib.import_module('.'.join(test.relative_to(base).with_suffix('').parts))
            if Path(module.__file__).resolve() != test:
                return False
            suite.addTest(unittest.defaultTestLoader.loadTestsFromName('.'.join(parts), module))
    if runner == 'pytest':
        import pytest

        class Results:
            passed = 0
            skipped = 0

            def pytest_runtest_makereport(self, item, call):
                if review is not None and call.when == "call" and call.excinfo is not None:
                    self.assertion = call.excinfo.errisinstance(AssertionError)

            def pytest_runtest_logreport(self, report):
                if review is not None and report.when == "call":
                    if report.failed and getattr(self, "assertion", False) and not hasattr(report, "wasxfail"):
                        review["assertion_failed"] = True
                    self.assertion = False
                if report.skipped:
                    self.skipped += 1
                if report.when == 'call' and report.passed:
                    self.passed += 1

        results = Results()
        # One attempt only. The rerun plugin starts a listener even without retries.
        args = ['-q', '-p', 'no:cacheprovider', '-p', 'no:rerunfailures', '-o', 'addopts=', *selectors]
        status = pytest.main(args, plugins=[results])
        return status == 0 and results.passed >= len(selectors) and not results.skipped
    result = unittest.TestResult()
    suite.run(result)
    if review is not None:
        review["assertion_failed"] = bool(result.failures)
    return (result.wasSuccessful() and result.testsRun == len(selectors)
            and not result.skipped and not result.expectedFailures)


def _observe_lines(root, sites, reached, origins):
    paths = {}
    pending = {}
    for site in sites[:512]:
        lines = paths.setdefault(str(root / site["file"]), {})
        lines.setdefault(site["line"], None)
        if site.get("assigned"):
            lines[site["assigned_at"]] = site["line"], site["assigned"]

    def trace(frame, event, arg):
        path = frame.f_code.co_filename
        if path not in paths:
            return None
        # The worker consuming a queued statement has lost its original stack.
        # A bounded strong reference prevents object-id reuse across test cases.
        if event in ("line", "return", "exception") and (prior := pending.pop(id(frame), None)):
            line, name = prior
            value = frame.f_locals.get(name)
            if event != "exception" and type(value) is str and len(value) <= 4096 and len(origins) < 512:
                origins[id(value)] = value, dict(file=path[len(str(root)) + 1:], line=line, function=frame.f_code.co_name)
        if event == 'line' and frame.f_lineno in paths[path]:
            if assignment := paths[path][frame.f_lineno]:
                pending[id(frame)] = assignment
            reached.add((path[len(str(root)) + 1:], frame.f_lineno))
        return trace

    return trace


def capture(root, selectors, runner, sites=None):
    """Run in the disposable package child. Only return evidence for passing tests."""
    root = Path(root).resolve()
    old_path, old_connect, cwd = sys.path[:], sqlite3.connect, os.getcwd()
    statements, schema, reached = [], set(), set()
    old_trace, old_thread = sys.gettrace(), threading.gettrace()
    failure = dict(ok=False, statements=[], schema=[], reached=[], error='tests_failed')
    try:
        if runner not in ('pytest', 'unittest') or not 1 <= len(selectors) <= 16:
            return failure
        os.chdir(root)
        sys.path[:0] = [str(root / 'src'), str(root)]
        origins = {}
        sqlite3.connect = sqlite3.dbapi2.connect = _observe(str(root) + os.sep, statements, schema, origins)
        if sites:
            trace = _observe_lines(root, sites, reached, origins)
            sys.settrace(trace)
            threading.settrace(trace)
        if _run(root, selectors, runner):
            return dict(ok=True, statements=statements, schema=sorted(schema)[:64], error='',
                        reached=[dict(file=path, line=line) for path, line in sorted(reached)])
        return failure
    finally:
        if sites:
            sys.settrace(old_trace)
            threading.settrace(old_thread)
        sqlite3.connect = sqlite3.dbapi2.connect = old_connect
        sys.path[:] = old_path
        os.chdir(cwd)


def review_test(root, selector, runner, site):
    """Run one selected test in a disposable child without database instrumentation."""
    root = Path(root).resolve()
    os.chdir(root)
    reached = set()
    outcome = {"assertion_failed": False}
    sys.settrace(_observe_lines(root, [site], reached, {}))
    try:
        outcome["passed"] = _run(root, [selector], runner, review=outcome)
    finally:
        sys.settrace(None)
    outcome["reached"] = (site["file"], site["line"]) in reached
    return outcome
