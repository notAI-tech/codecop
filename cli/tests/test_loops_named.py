"""loop_context: a function that is only named on the path (registered, not called) makes the loop a guess."""

from test_loops import ctx, run, site

PY = '''
class Scheduler:
    def register(self, name, fn):
        self.jobs = {name: fn}


class Purger:
    def __init__(self, conn, scheduler):
        self.conn = conn
        scheduler.register("purge", self.purge_rooms)

    def purge_rooms(self):
        self.conn.execute("DELETE FROM rooms WHERE expired")


def build(conn, scheduler, names):
    counts = {}
    for name in names:
        Purger(conn, scheduler)
    for key in counts:
        Purger(conn, scheduler)
'''


def test_registered_callback_is_not_a_call_and_an_empty_map_is_not_a_fixed_list(tmp_path):
    inv = run(tmp_path, {"app/purge.py": PY})
    got = ctx(site(inv, "DELETE FROM rooms"))
    assert len(got) == 2
    for c in got:
        # the constructor names purge_rooms and never calls it: reachable from the loop, not run by it
        assert c["verified"] is False and c["named_not_called_at_hop"] == 1 and "constructor" in c["note"]
    assert [c["kind"] for c in got] == ["per-item", "per-item"]     # `counts = {}` is not a list written in the source
    assert got[1]["source"] == "local"
