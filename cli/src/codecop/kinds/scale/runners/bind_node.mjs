// CodeCop's own program for the bind-parameter ceiling (kinds/scale/bindlimit.py): one Node driver, the library's id-list
// construct against the sandbox's tables, as written and in the two fixed forms. Nothing of the repository runs here.
// stdin: {construct, dsn, neon?: {endpoint, url}, groups: [{g, n}], extra, forms}
// stdout: one JSON line {versions, results: [{g, n, form, ok, rows, hash, ms, error}]}
// Tables (seeded by CodeCop): codecop_bind_src(id uuid, g int), codecop_bind_tgt(id uuid, ref uuid, g int).
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'

const req = JSON.parse(readFileSync(0, 'utf8'))
// the drivers come from CodeCop's cache (CODECOP_NODE_MODULES), loaded as CommonJS so drizzle's parts are one copy
const require = createRequire((process.env.CODECOP_NODE_MODULES || '.') + '/')
const versions = {}
const pkg = (name) => (name.startsWith('@') ? name.split('/').slice(0, 2) : name.split('/').slice(0, 1)).join('/')
const load = async (name) => {
  const mod = require(name)
  try { versions[pkg(name)] = JSON.parse(readFileSync(join(process.env.CODECOP_NODE_MODULES || '.', pkg(name), 'package.json'), 'utf8')).version } catch { /* version not readable */ }
  return mod
}
const hashOf = (ids) => createHash('sha256').update([...ids].map(String).sort().join('\n')).digest('hex').slice(0, 16)
const short = (e) => String(e?.cause?.message ?? e?.message ?? e).split('\n')[0].slice(0, 200)
const extra = Number(req.extra || 0)
const c = req.construct

let close = async () => {}
let read, forms
const placeholders = (from, n) => Array.from({ length: n }, (_, i) => '$' + (from + i)).join(',')
const raw = (q) => ({
  read: async (g) => (await q('SELECT id FROM codecop_bind_src WHERE g = $1', [g])).map((r) => r.id),
  as_written: async (g, ids) => q(`SELECT id FROM codecop_bind_tgt WHERE ${Array.from({ length: extra }, (_, i) => `g = $${i + 1} AND `).join('')}ref IN (${placeholders(extra + 1, ids.length)})`,
    [...Array(extra).fill(g), ...ids]),
  array: async (g, ids) => q('SELECT id FROM codecop_bind_tgt WHERE ref = ANY($1::uuid[])', [ids]),
  subquery: async (g) => q('SELECT id FROM codecop_bind_tgt WHERE ref IN (SELECT id FROM codecop_bind_src WHERE g = $1)', [g]),
})

async function drizzleForms(db) {
  const { pgTable, uuid, integer } = await load('drizzle-orm/pg-core')
  const { and, eq, inArray, sql } = await load('drizzle-orm')
  const src = pgTable('codecop_bind_src', { id: uuid('id'), g: integer('g') })
  const tgt = pgTable('codecop_bind_tgt', { id: uuid('id'), ref: uuid('ref'), g: integer('g') })
  const sel = () => db.select({ id: tgt.id }).from(tgt)
  return {
    read: async (g) => (await db.select({ id: src.id }).from(src).where(eq(src.g, g))).map((r) => r.id),
    as_written: async (g, ids) => sel().where(and(...Array.from({ length: extra }, () => eq(tgt.g, g)), inArray(tgt.ref, ids))),
    array: async (g, ids) => sel().where(sql`${tgt.ref} = ANY(${sql.param(ids)})`),
    subquery: async (g) => sel().where(inArray(tgt.ref, db.select({ id: src.id }).from(src).where(eq(src.g, g)))),
  }
}

if (c === 'node_postgres' || c === 'drizzle_node_postgres') {
  const pgm = await load('pg')
  const pg = pgm.Pool ? pgm : pgm.default
  const pool = new pg.Pool({ connectionString: req.dsn, max: 2 })
  close = () => pool.end()
  if (c === 'node_postgres') forms = raw(async (text, args) => (await pool.query(text, args)).rows)
  else forms = await drizzleForms((await load('drizzle-orm/node-postgres')).drizzle(pool))
} else if (c === 'postgres_js' || c === 'drizzle_postgres_js') {
  const pjs = await load('postgres')
  const postgres = typeof pjs === 'function' ? pjs : pjs.default
  const s = postgres(req.dsn, { max: 2, onnotice: () => {} })
  close = () => s.end({ timeout: 1 })
  if (c === 'postgres_js') {
    forms = {
      read: async (g) => (await s`SELECT id FROM codecop_bind_src WHERE g = ${g}`).map((r) => r.id),
      as_written: async (g, ids) => {
        let cond = s``
        for (let i = 0; i < extra; i++) cond = s`${cond} g = ${g} AND`
        return s`SELECT id FROM codecop_bind_tgt WHERE ${cond} ref IN ${s(ids)}`
      },
      array: async (g, ids) => s`SELECT id FROM codecop_bind_tgt WHERE ref = ANY(${ids}::uuid[])`,
      subquery: async (g) => s`SELECT id FROM codecop_bind_tgt WHERE ref IN (SELECT id FROM codecop_bind_src WHERE g = ${g})`,
    }
  } else forms = await drizzleForms((await load('drizzle-orm/postgres-js')).drizzle(s))
} else if (c === 'neon_http' || c === 'drizzle_neon_http') {
  const { neon, neonConfig } = await load('@neondatabase/serverless')
  neonConfig.fetchEndpoint = () => req.neon.endpoint
  const q = neon(req.neon.url)
  if (c === 'neon_http') forms = raw(async (text, args) => q.query(text, args))
  else forms = await drizzleForms((await load('drizzle-orm/neon-http')).drizzle(q))
} else {
  console.log(JSON.stringify({ error: `no construct ${c}` }))
  process.exit(0)
}

const results = []
for (const { g, n } of req.groups) {
  let ids
  try { ids = await forms.read(g) } catch (e) { results.push({ g, n, form: 'read', ok: false, error: short(e) }); continue }
  for (const form of req.forms) {
    const t = performance.now()
    try {
      const rows = await Promise.race([forms[form](g, ids), new Promise((_, rej) => setTimeout(() => rej(new Error('no answer within the time limit')), (req.timeout_s || 60) * 1000))])
      results.push({ g, n, ids: ids.length, form, ok: true, rows: rows.length, hash: hashOf(rows.map((r) => r.id)), ms: +(performance.now() - t).toFixed(1) })
    } catch (e) {
      results.push({ g, n, ids: ids.length, form, ok: false, error: short(e), ms: +(performance.now() - t).toFixed(1) })
    }
  }
}
try { await close() } catch { /* closing is not measured */ }
console.log(JSON.stringify({ versions, node: process.version, results }))
process.exit(0)
