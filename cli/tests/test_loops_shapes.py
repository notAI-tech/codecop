"""loop_context: shapes of loops (paging, backwards, drains), collections filled from a query, test code."""

from test_loops import ctx, line_of, run, site


TS_TABLE = '''
import express from "express";
import { pool } from "./db";

const app = express();

async function loadA(tenant: string) {
  return pool.query("SELECT 1 FROM table_a WHERE tenant = $1", [tenant]);
}

async function loadConst() {
  return pool.query("SELECT 1 FROM table_c");
}

async function all(tenants: string[]) {
  await Promise.all(tenants.map(loadA));
  for (let attempt = 0; attempt < 3; attempt++) {
    await loadConst();
  }
}

app.post("/all", async (req, res) => {
  res.json(await all(req.body.tenants));
});
'''


def test_a_function_handed_to_map_by_name_and_a_retry_loop(tmp_path):
    inv = run(tmp_path, {"src/db.ts": 'import { Pool } from "pg";\nexport const pool = new Pool();\n', "src/all.ts": TS_TABLE})
    a = ctx(site(inv, "FROM table_a"))
    assert [(c["hop"], c["form"], c["kind"], c["uses_loop_var"]) for c in a] == [(1, "callback", "per-item", True)]
    assert a[0]["line"] == line_of(TS_TABLE, "tenants.map(loadA)") and a[0]["source"] == "parameter"
    assert "verified" not in a[0]       # handed to map by name: the iterator calls it once per item
    c = ctx(site(inv, "FROM table_c"))
    assert [(x["hop"], x["kind"], x["uses_loop_var"]) for x in c] == [(1, "retry-poll", False)]


