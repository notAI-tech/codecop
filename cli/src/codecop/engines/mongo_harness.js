// CodeCop's MongoDB sandbox harness: one mongosh session that reads one JSON request per line on stdin and answers one
// JSON line on stdout (engines/mongodb.py). Requests: run, fill, relmap, relcheck, measure, hash, stats, copy, seq, hash_where.
// Every value it generates is a function of the document number and a seed, so the same request loads the same data.
const fs = require('fs');
const crypto = require('crypto');
const DB = db.getSiblingDB(typeof CODECOP_DB === 'string' ? CODECOP_DB : 'codecop');
const REL = {};
let ROWS = [];
const PAGE_BYTES = 16000;
const MARK = /^«([^«»]*)»$/;

const inbuf = Buffer.alloc(1 << 20);
let pending = '';
function readLine() {
  for (;;) {
    const i = pending.indexOf('\n');
    if (i >= 0) { const l = pending.slice(0, i); pending = pending.slice(i + 1); return l; }
    let n = 0;
    try { n = fs.readSync(0, inbuf, 0, inbuf.length, null); } catch (e) {
      if (e.code === 'EAGAIN') continue;
      if (e.code === 'EOF') return null;
      throw e;
    }
    if (n === 0) { if (!pending.length) return null; const l = pending; pending = ''; return l; }
    pending += inbuf.toString('utf8', 0, n);
  }
}

// ---- deterministic values
function mix(n, s) {
  let h = Math.imul((n >>> 0) ^ 0x9e3779b9, 0x85ebca6b) ^ Math.imul(((n / 4294967296) >>> 0) + s + 1, 0xc2b2ae35);
  h ^= h >>> 16; h = Math.imul(h, 0x7feb352d); h ^= h >>> 15; h = Math.imul(h, 0x846ca68b); h ^= h >>> 16;
  return h >>> 0;
}
function u(n, s) { return mix(n, s) / 4294967296; }
function oid(n) { return ObjectId(Math.floor(n).toString(16).padStart(24, '0').slice(-24)); }
const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
function text(n, s, len) {
  let out = '';
  for (let i = 0; out.length < len; i++) {
    const h = mix(n * 131 + i, s);
    for (let k = 0; k < 4 && out.length < len; k++) out += LETTERS[(h >>> (k * 8)) % 62];
  }
  return out;
}

function typed(value, type) {
  if (value === null || value === undefined || value === 'NULL') return null;
  const t = (type || '').toLowerCase();
  if (t.includes('objectid')) return /^[0-9a-f]{24}$/i.test(String(value)) ? ObjectId(String(value)) : value;
  if (t.includes('number') || t.includes('decimal') || t.includes('int') || t.includes('double')) { const x = Number(value); return isNaN(x) ? value : x; }
  if (t.includes('date')) { const d = new Date(value); return isNaN(d.getTime()) ? value : d; }
  if (t.includes('bool')) return value === true || value === 'true' || value === 't' || value === 1 || value === '1';
  return value;
}

function fromIndex(idx, type, prefix) {
  const t = (type || '').toLowerCase();
  if (t.includes('objectid')) return oid(idx);
  if (t.includes('number') || t.includes('int') || t.includes('double') || t.includes('decimal')) return idx;
  if (t.includes('date')) return new Date(Date.UTC(2000, 0, 1) + idx * 1000);
  return prefix + idx;
}

function value(col, n, clock) {
  const s = col.seed, t = col.type;
  let v;
  if (col.rel) {
    const keys = REL[col.rel] || [];
    const d = keys.length;
    if (!d) return null;
    const i = col.distribution === 'skewed' && d > 1 ? Math.min(Math.floor(Math.exp(u(n, s) * Math.log(d))) - 1, d - 1) : mix(n, s) % d;
    v = keys[Math.max(i, 0)];
  } else switch (col.kind) {
    case 'unique': v = fromIndex(n, t, col.prefix); break;
    case 'key': {
      const d = Math.max(col.distinct || 1, 1);
      const i = col.distribution === 'skewed' && d > 1 ? Math.min(Math.floor(Math.exp(u(n, s) * Math.log(d))) - 1, d - 1) : mix(n, s) % d;
      v = fromIndex(Math.max(i, 0), t, col.prefix); break;
    }
    case 'categorical': {
      const vals = col.values || [];
      const total = vals.reduce((a, x) => a + (x.weight === undefined ? 1 : Number(x.weight)), 0) || 1;
      let r = u(n, s) * total, pick = vals.length ? vals[vals.length - 1].value : null;
      for (const x of vals) { r -= (x.weight === undefined ? 1 : Number(x.weight)); if (r < 0) { pick = x.value; break; } }
      v = typed(pick, t); break;
    }
    case 'int': case 'float': {
      const lo = Number(col.min || 0), hi = Number(col.max === undefined ? 1000 : col.max);
      let x = u(n, s);
      if (col.distribution === 'skewed') x = x * x * x * x;
      v = lo + x * Math.max(hi - lo, 1);
      if (col.kind === 'int') v = Math.floor(v);
      break;
    }
    case 'timestamp': {
      let x = u(n, s);
      if (col.distribution === 'skewed') x = x * x;
      // distinct to the millisecond: a sort on time has no ties to break by chance
      v = new Date(clock - Math.floor(x * Math.max(col.days_back || 30, 0.001) * 86400000) - (n % 1000));
      break;
    }
    case 'text': v = text(n, s, Math.max(col.len || 1, 1)); break;
    case 'constant': v = typed(col.value, t); break;
    default: v = null;
  }
  if (col.pinned && col.pinned.length) {
    let r = u(n, s + 7), acc = 0;
    for (const p of col.pinned) { acc += Number(p.share); if (r < acc) { v = typed(p.value, t); break; } }
  }
  if (col.null_fraction && u(n, s + 11) < col.null_fraction) v = null;
  return v;
}

function setPath(doc, path, v) {
  const parts = path.split('.');
  let o = doc;
  for (let i = 0; i < parts.length - 1; i++) { if (typeof o[parts[i]] !== 'object' || o[parts[i]] === null) o[parts[i]] = {}; o = o[parts[i]]; }
  o[parts[parts.length - 1]] = v;
}

// one document: plain paths set directly; a path through an array (`tags[]`, `items[].sku`) fills an array whose
// length is a function of the document number
function makeDoc(req, n) {
  const doc = {};
  const fixed = {};
  for (const f of req.fixtures || []) {
    const hit = f.lo !== undefined ? (n >= f.lo && n < f.hi) : ((mix(n, 7777) % f.slots) >= f.a && (mix(n, 7777) % f.slots) < f.b);
    if (hit) for (const k of Object.keys(f.values)) if (!(k in fixed)) fixed[k] = f.values[k];
  }
  const arrays = {};
  for (const col of req.columns) {
    const name = col.name;
    const at = name.indexOf('[]');
    if (at < 0) {
      setPath(doc, name, name in fixed ? typed(fixed[name], col.type) : value(col, n, req.clock));
      continue;
    }
    const head = name.slice(0, at), rest = name.slice(at + 2).replace(/^\./, '');
    if (!arrays[head]) {
      const most = Math.max(req.array_max || 0, 0);
      const len = most ? mix(n, 4242 + head.length) % (most + 1) : 0;
      arrays[head] = { len, items: [] };
      setPath(doc, head, arrays[head].items);
    }
    const a = arrays[head];
    for (let j = 0; j < a.len; j++) {
      const v = value(col, n * 64 + j, req.clock);
      if (!rest) a.items[j] = v;
      else { if (typeof a.items[j] !== 'object' || a.items[j] === null) a.items[j] = {}; setPath(a.items[j], rest, v); }
    }
  }
  if (!('_id' in doc)) doc._id = oid(n);
  return doc;
}

function fill(req) {
  const coll = DB.getCollection(req.coll);
  const chunk = Math.max(req.chunk || 1000, 1);
  let inserted = 0, errors = 0, first = '';
  for (let start = req.start; start < req.start + req.n; start += chunk) {
    const docs = [];
    for (let n = start; n < Math.min(start + chunk, req.start + req.n); n++) docs.push(makeDoc(req, n));
    try {
      inserted += coll.insertMany(docs, { ordered: false }).insertedIds ? docs.length : 0;
    } catch (e) {
      const got = (e.result && (e.result.insertedCount !== undefined ? e.result.insertedCount : e.result.nInserted)) || 0;
      inserted += got;
      errors += docs.length - got;
      if (!first) first = String(e.message || e).slice(0, 300);
      if (!(e.code === 11000 || /E11000/.test(String(e.message)))) throw e;
    }
  }
  return { ok: 1, inserted, rejected: errors, first_error: first };
}

// ---- binding run-time values: every "«name»" left in a command takes the value a drawn document holds at the field
// it is compared with (an equality then matches real documents). A whole list under $in / $nin / $all takes the values
// of a few drawn documents.
const LISTS = ['$in', '$nin', '$all'];
function marks(x, path, out, op) {
  if (typeof x === 'string') { const m = MARK.exec(x); if (m) out.push({ name: m[1], path, op, list: LISTS.includes(op) }); return out; }
  if (Array.isArray(x)) { x.forEach((y) => marks(y, path, out)); return out; }
  if (x && typeof x === 'object' && !(x instanceof Date) && !(x._bsontype)) {
    for (const k of Object.keys(x)) marks(x[k], k.startsWith('$') ? path : (path ? path + '.' + k : k), out, k);
  }
  return out;
}
function getPath(doc, path) {
  let o = doc;
  for (const p of path.split('.')) { if (o === null || o === undefined) return undefined; o = Array.isArray(o) ? (o.length ? o[0][p] : undefined) : o[p]; }
  return Array.isArray(o) ? o[0] : o;
}
function replace(x, values) {
  if (typeof x === 'string') { const m = MARK.exec(x); return m && m[1] in values ? values[m[1]] : x; }
  if (Array.isArray(x)) return x.map((y) => replace(y, values));
  if (x && typeof x === 'object' && !(x instanceof Date) && !(x._bsontype)) {
    const o = {};
    for (const k of Object.keys(x)) o[k] = replace(x[k], values);
    return o;
  }
  return x;
}
function collOf(cmd) {
  for (const k of ['find', 'aggregate', 'count', 'distinct', 'update', 'delete', 'insert', 'findAndModify']) if (typeof cmd[k] === 'string') return k + ':' + cmd[k];
  return '';
}
function filterOf(cmd) {
  if (cmd.find) return cmd.filter || {};
  if (cmd.aggregate) { const m = (cmd.pipeline || []).find((s) => s.$match); return m ? m.$match : {}; }
  if (cmd.distinct) return cmd.query || {};
  if (cmd.count) return cmd.query || {};
  if (cmd.update) return ((cmd.updates || [])[0] || {}).q || {};
  if (cmd.delete) return ((cmd.deletes || [])[0] || {}).q || {};
  if (cmd.findAndModify) return cmd.query || {};
  return {};
}
// where a filter's values can be drawn from: the collection, or for a pipeline's $match the output of the stages
// before it (a $match after a $group compares computed fields no stored document has)
function sources(cmd) {
  if (!cmd.aggregate) return [{ filter: filterOf(cmd), prefix: [] }];
  const pipe = cmd.pipeline || [];
  return pipe.map((s, i) => (s && s.$match ? { filter: s.$match, prefix: pipe.slice(0, i) } : null)).filter((x) => x);
}
const DRAWN = 1000, LIST_SIZE = 3;
// the filter's parts fixed in the code (`exchange: "x"`, `$in` of a literal list): a document is drawn among those that
// hold them, so the values bound next to them come from a document the whole filter can match
function literal(filter) {
  const out = {};
  for (const k of Object.keys(filter || {})) {
    if (k.startsWith('$') || k.includes('«')) continue;
    const v = filter[k];
    const plain = (x) => x === null || ['number', 'boolean'].includes(typeof x) || (typeof x === 'string' && !MARK.test(x)) || x instanceof Date || !!(x && x._bsontype);
    if (plain(v)) out[k] = v;
    else if (v && typeof v === 'object' && !Array.isArray(v)) {
      if ('$eq' in v && plain(v.$eq)) out[k] = v.$eq;
      else if (Array.isArray(v.$in) && v.$in.every(plain)) out[k] = { $in: v.$in };
    }
  }
  return out;
}
// `heavy`: the field of the filter's first run-time equality; the document is drawn among those holding its most common
// value (the heavy tenant, as the SQL bench binds), so a lookup is measured where it has the most to read
function drawer(name, prefix, filter, heavy) {
  const coll = DB.getCollection(name);
  if (!prefix.length) {
    let where = literal(filter);
    if (heavy) {
      try {
        const top = coll.aggregate([{ $match: where }, { $group: { _id: '$' + heavy, n: { $sum: 1 } } }, { $match: { _id: { $ne: null } } },
          { $sort: { n: -1, _id: 1 } }, { $limit: 1 }], { allowDiskUse: true }).toArray()[0];
        if (top && top.n > 1 && !Array.isArray(top._id)) where = Object.assign({}, where, { [heavy]: top._id });
      } catch (e) { /* drawn from every document */ }
    }
    let total = Object.keys(where).length ? coll.countDocuments(where) : 0;
    if (!total) { where = {}; total = coll.estimatedDocumentCount(); }
    return (r) => (total ? coll.find(where).sort({ _id: 1 }).skip(r % total).limit(1).toArray()[0] : undefined);
  }
  let docs = [];
  if (!marks(prefix, '', []).length) {
    try { docs = coll.aggregate(prefix.concat([{ $sort: { _id: 1 } }, { $limit: DRAWN }]), { allowDiskUse: true }).toArray(); } catch (e) { docs = []; }
  }
  return (r) => (docs.length ? docs[r % docs.length] : undefined);
}
function bind(cmd, params, seed) {
  cmd = replace(cmd, params || {});
  const bound = {};
  for (let i = 0; i < sources(cmd).length; i++) {
    const src = sources(cmd)[i];
    const left = marks(src.filter, '', []).filter((m) => !(m.name in bound));
    if (!left.length) continue;
    const eq = left.find((m) => !m.list && (m.op === '$eq' || !String(m.op || '').startsWith('$')));
    const draw = drawer(collOf(cmd).split(':')[1], src.prefix, src.filter, eq && eq.path);
    const lists = {};
    const short = () => left.some((m) => (m.list ? (lists[m.name] || []).length < LIST_SIZE : !(m.name in bound)));
    // a drawn document that lacks a field (an empty array, a null) gives that value up to the next one drawn
    for (let k = 0; k < 25 && short(); k++) {
      const doc = draw(mix((seed || 1) + k, 99));
      if (!doc) break;
      for (const m of left) {
        const v = getPath(doc, m.path);
        if (v === undefined || v === null) continue;
        if (!m.list) { if (!(m.name in bound)) bound[m.name] = v; continue; }
        const l = (lists[m.name] = lists[m.name] || []);
        if (l.length < LIST_SIZE && !l.some((x) => EJSON.stringify(x) === EJSON.stringify(v))) l.push(v);
        bound[m.name] = l;
      }
    }
    cmd = replace(cmd, bound);
  }
  const still = marks(cmd, '', []).map((m) => m.name);
  return { cmd, bound, unbound: [...new Set(still)] };
}

// ---- measuring
function stagesOf(plan, out) {
  if (!plan || typeof plan !== 'object') return out;
  if (plan.stage) out.push(plan);
  for (const k of ['inputStage', 'queryPlan']) if (plan[k]) stagesOf(plan[k], out);
  for (const k of ['inputStages']) if (Array.isArray(plan[k])) plan[k].forEach((p) => stagesOf(p, out));
  return out;
}
function planText(plan, depth) {
  if (!plan || typeof plan !== 'object') return '';
  plan = plan.queryPlan || plan;
  let line = '  '.repeat(depth) + (depth ? '-> ' : '') + plan.stage;
  if (plan.indexName) line += ' ' + plan.indexName + ' ' + EJSON.stringify(plan.keyPattern || {});
  if (plan.sortPattern) line += ' ' + EJSON.stringify(plan.sortPattern);
  let out = [line];
  if (plan.inputStage) out.push(planText(plan.inputStage, depth + 1));
  for (const p of plan.inputStages || []) out.push(planText(p, depth + 1));
  return out.join('\n');
}
function statsOf(ex) {
  // find, count, distinct, write: top-level; an aggregate the engine pushed down whole: top-level too; else the first
  // stage's $cursor, with the pipeline's own stages after it
  if (ex.executionStats) return { es: ex.executionStats, qp: ex.queryPlanner, rest: [] };
  if (Array.isArray(ex.stages) && ex.stages[0] && ex.stages[0].$cursor) {
    const c = ex.stages[0].$cursor;
    return { es: c.executionStats, qp: c.queryPlanner, rest: ex.stages.slice(1).map((s) => Object.keys(s).find((k) => k.startsWith('$'))) };
  }
  return { es: null, qp: ex.queryPlanner, rest: [] };
}
function canonical(x) {
  if (Array.isArray(x)) return x.map(canonical);
  if (x && typeof x === 'object' && !(x instanceof Date) && !(x._bsontype)) {
    const o = {};
    for (const k of Object.keys(x).sort()) o[k] = canonical(x[k]);
    return o;
  }
  return x;
}
function serverStamped(id) { return id && id._bsontype === 'ObjectId' && id.getTimestamp().getTime() > 0; }
function docSize(d) { return typeof bsonsize === 'function' ? bsonsize(d) : EJSON.stringify(d).length; }
function hashDocs(docs, omit) {
  const lines = docs.map((d) => {
    if (omit && omit.length && d && typeof d === 'object') {
      d = Object.assign({}, d);
      for (const k of omit) delete d[k];
      if (serverStamped(d._id)) delete d._id;
    }
    return EJSON.stringify(canonical(d), { relaxed: false });
  }).sort();
  const h = crypto.createHash('sha256');
  for (const l of lines) h.update(l + '\n');
  return { hash: h.digest('hex').slice(0, 16), n: docs.length, bytes: docs.reduce((a, d) => a + docSize(d), 0) };
}
function results(cmd) {
  const r = DB.runCommand(cmd);
  if (!r.ok) throw new Error(r.errmsg || 'command failed');
  if (cmd.distinct) return (r.values || []).map((v) => ({ v }));
  if (!r.cursor) return [r];
  let docs = r.cursor.firstBatch.slice();
  let id = r.cursor.id;
  const name = r.cursor.ns.split('.').slice(1).join('.');
  while (id && !(typeof id.isZero === 'function' ? id.isZero() : Number(id) === 0)) {
    const more = DB.runCommand({ getMore: id, collection: name });
    if (!more.ok) throw new Error(more.errmsg || 'getMore failed');
    docs = docs.concat(more.cursor.nextBatch);
    id = more.cursor.id;
  }
  return docs;
}
function isWrite(cmd) { return !!(cmd.update || cmd.delete || cmd.insert || cmd.findAndModify); }

function scratchCopy(name) {
  const to = 'codecop_scratch_' + name;
  DB.getCollection(to).drop();
  DB.getCollection(name).aggregate([{ $match: {} }, { $out: to }]).toArray();
  const ix = DB.getCollection(name).getIndexes().filter((i) => i.name !== '_id_').map((i) => { const o = Object.assign({}, i); delete o.v; delete o.ns; return o; });
  if (ix.length) DB.runCommand({ createIndexes: to, indexes: ix });
  return to;
}
function retarget(cmd, to) {
  const out = Object.assign({}, cmd);
  for (const k of ['update', 'delete', 'insert', 'findAndModify']) if (typeof out[k] === 'string') out[k] = to;
  return out;
}

// MongoDB reads the command's name from its first key; the contract stores the keys sorted
const NAMES = ['find', 'aggregate', 'count', 'distinct', 'update', 'delete', 'insert', 'findAndModify', 'createIndexes', 'dropIndexes', 'create', 'drop'];
function ordered(cmd) {
  const head = NAMES.find((k) => typeof cmd[k] === 'string');      // a findAndModify also has an `update` (its document)
  if (!head) return cmd;
  const out = { [head]: cmd[head] };
  for (const k of Object.keys(cmd)) if (k !== head) out[k] = cmd[k];
  return out;
}
function measure(req) {
  const b = bind(ordered(req.cmd), req.params, req.seed);
  if (b.unbound.length) return { ok: 0, error: 'run-time values that no document could bind: ' + b.unbound.join(', '), unbound: b.unbound };
  let cmd = b.cmd;
  const runs = [];
  let first = null, plan = '', stages = [], sortInfo = {};
  const name = collOf(cmd).split(':')[1];
  if (isWrite(cmd)) {
    // a write is explained (which does not apply it) on the collection; its effect is shown on a scratch copy
    for (let i = 0; i < Math.max(req.runs || 1, 1); i++) {
      const ex = DB.runCommand({ explain: cmd, verbosity: 'executionStats' });
      if (!ex.ok) return { ok: 0, error: ex.errmsg || 'explain failed' };
      const s = statsOf(ex);
      runs.push({ docs: s.es.totalDocsExamined, keys: s.es.totalKeysExamined, ms: s.es.executionTimeMillis, n: s.es.nReturned || 0 });
      if (!first) { first = s; plan = planText(s.qp && s.qp.winningPlan, 0); stages = stagesOf(s.qp && s.qp.winningPlan, []).map((x) => x.stage); }
    }
    const to = scratchCopy(name);
    const w = DB.runCommand(retarget(cmd, to));
    if (!w.ok) return { ok: 0, error: w.errmsg || 'write failed' };
    const h = hashDocs(DB.getCollection(to).find({}).toArray(), req.omit || []);
    DB.getCollection(to).drop();
    return finish(runs, plan, stages, {}, { hash: h.hash, n: w.n || 0, bytes: null }, b.bound, true);
  }
  for (let i = 0; i < Math.max(req.runs || 1, 1) + 1; i++) {
    const ex = DB.runCommand({ explain: cmd, verbosity: 'executionStats' });
    if (!ex.ok) return { ok: 0, error: ex.errmsg || 'explain failed' };
    const s = statsOf(ex);
    if (!s.es) return { ok: 0, error: 'explain gave no executionStats' };
    if (i === 0) { first = s; continue; }       // a warm-up
    runs.push({ docs: s.es.totalDocsExamined, keys: s.es.totalKeysExamined, ms: s.es.executionTimeMillis, n: s.es.nReturned });
    plan = planText(s.qp && s.qp.winningPlan, 0) + (s.rest.length ? '\n(then ' + s.rest.join(', ') + ')' : '');
    const all = stagesOf(s.qp && s.qp.winningPlan, []);
    stages = all.map((x) => x.stage);
    for (const st of stagesOf(s.es.executionStages, [])) {
      if (/SORT/.test(st.stage) && st.stage !== 'SORT_KEY_GENERATOR') sortInfo = { bytes: st.totalDataSizeSorted || 0, spilled: !!st.usedDisk };
    }
  }
  const docs = results(cmd);
  const h = hashDocs(docs, []);
  return finish(runs, plan, stages, sortInfo, h, b.bound, false);
}
function finish(runs, plan, stages, sortInfo, h, bound, write) {
  const last = runs[runs.length - 1];
  const ms = runs.map((r) => r.ms).sort((a, b) => a - b);
  return {
    ok: 1, docs_examined: last.docs, keys_examined: last.keys, returned: write ? last.n : h.n, result_bytes: h.bytes,
    result_hash: h.hash, runs: runs.map((r) => r.ms), median_ms: ms[Math.floor(ms.length / 2)],
    repeatable: new Set(runs.map((r) => r.docs + '/' + r.keys)).size === 1, plan, stages: [...new Set(stages)],
    blocking_sort: stages.some((s) => s === 'SORT'), sort_bytes: sortInfo.bytes || 0, sort_spilled: !!sortInfo.spilled,
    collection_scan: stages.includes('COLLSCAN'), bound, write,
  };
}

function relmap(req) {
  const coll = DB.getCollection(req.parent);
  const keys = coll.distinct(req.key, { [req.key]: { $ne: null } }).sort((a, b) => (String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0));
  REL[req.id] = keys.slice(0, Math.max(req.limit || keys.length, 1));
  return { ok: 1, total: REL[req.id].length };
}
function relcheck(req) {
  const keys = REL[req.id] || [];
  const checked = DB.getCollection(req.coll).countDocuments({ [req.column]: { $ne: null } });
  const orphans = DB.getCollection(req.coll).countDocuments({ [req.column]: { $ne: null, $nin: keys } });
  return { ok: 1, orphans, mismatched: 0, checked, parents: keys.length };
}
function stats(req) {
  const s = DB.runCommand({ collStats: req.coll });
  if (!s.ok) return { ok: 1, rows: 0, indexes: 0, bytes_on_disk: 0 };
  return { ok: 1, rows: s.count, avg_bytes: s.avgObjSize || 0, data_bytes: s.size, heap_bytes: s.storageSize, index_bytes: s.totalIndexSize,
           bytes_on_disk: s.storageSize + s.totalIndexSize, indexes: s.nindexes, index_sizes: s.indexSizes };
}

// a loop's commands in one request (loopmongo.py), each bound already. Reads (`explain`): documents and index keys
// examined summed from executionStats, and the documents each command returns. Writes: run in order, examined counted
// from serverStatus around them (explain takes one write statement only). `ms`: the commands' own run in this session.
function examinedNow() { const q = DB.serverStatus().metrics.queryExecutor; return [Number(String(q.scannedObjects)), Number(String(q.scanned))]; }
function seq(req) {
  const out = { ok: 1, docs_examined: 0, keys_examined: 0, ms: 0, results: [] };
  for (const c of req.explain ? req.cmds : []) {
    const ex = DB.runCommand({ explain: ordered(c), verbosity: 'executionStats' });
    if (!ex.ok) return { ok: 0, error: ex.errmsg || 'explain failed' };
    const s = statsOf(ex);
    if (!s.es) return { ok: 0, error: 'explain gave no executionStats' };
    out.docs_examined += s.es.totalDocsExamined; out.keys_examined += s.es.totalKeysExamined;
  }
  const before = req.explain ? null : examinedNow();
  const t0 = Date.now();
  for (const c of req.cmds) {
    if (req.explain) { out.results.push(results(ordered(c))); continue; }
    const r = DB.runCommand(ordered(c));
    if (!r.ok) return { ok: 0, error: r.errmsg || 'command failed' };
    out.results.push({ n: r.n || 0, errors: (r.writeErrors || []).length, first_error: ((r.writeErrors || [])[0] || {}).errmsg || '' });
  }
  out.ms = Date.now() - t0;
  if (before) { const now = examinedNow(); out.docs_examined = now[0] - before[0]; out.keys_examined = now[1] - before[1]; }
  return out;
}

function handle(req) {
  switch (req.op) {
    case 'run': { const r = DB.runCommand(ordered(req.cmd)); return r.ok ? { ok: 1, result: r } : { ok: 0, error: r.errmsg || 'failed', code: r.code }; }
    case 'fill': return fill(req);
    case 'relmap': return relmap(req);
    case 'relcheck': return relcheck(req);
    case 'measure': return measure(req);
    case 'rows': {       // the documents a read returns, run-time values bound as `measure` binds them, in pages
      if (!req.from) {    // (one printed line of more than some tens of kB does not reach the reader whole)
        const b = bind(ordered(req.cmd), req.params, req.seed);
        if (b.unbound.length) return { ok: 0, error: 'run-time values that no document could bind: ' + b.unbound.join(', ') };
        ROWS = results(b.cmd);
      }
      const page = [];
      let i = req.from || 0, size = 0;
      for (; i < ROWS.length && (!page.length || size < PAGE_BYTES); i++) { page.push(ROWS[i]); size += EJSON.stringify(ROWS[i]).length; }
      return { ok: 1, rows: page, next: i < ROWS.length ? i : null };
    }
    case 'hash': return Object.assign({ ok: 1 }, hashDocs(DB.getCollection(req.coll).find({}).toArray(), req.omit || []));
    case 'stats': return stats(req);
    case 'seq': return seq(req);
    case 'copy': return { ok: 1, name: scratchCopy(req.coll) };
    case 'hash_where': return Object.assign({ ok: 1, total: DB.getCollection(req.coll).countDocuments({}) },
      hashDocs(DB.getCollection(req.coll).find(req.filter || {}).toArray(), req.omit || []));
    case 'version': return { ok: 1, version: DB.version() };
    case 'checkpoint': return db.getSiblingDB('admin').runCommand({ fsync: 1 });     // sizes on disk as written
    default: return { ok: 0, error: 'unknown request ' + req.op };
  }
}

// print() loses an answer longer than about 64 KB on a pipe (the reader never sees its line end); stdout is written whole
function emit(s) {
  const b = Buffer.from(s + '\n');
  for (let off = 0; off < b.length;) {
    try { off += fs.writeSync(1, b, off, b.length - off); } catch (e) { if (e.code !== 'EAGAIN') throw e; }
  }
}

let line;
emit(JSON.stringify({ ok: 1, ready: true }));
while ((line = readLine()) !== null) {
  if (!line.trim()) continue;
  let out;
  try { out = handle(EJSON.parse(line)); } catch (e) { out = { ok: 0, error: String((e && e.message) || e).slice(0, 2000) }; }
  emit(EJSON.stringify(out, { relaxed: true }));
}
