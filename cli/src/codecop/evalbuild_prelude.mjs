// CodeCop's stand-ins for builder evaluation (evalbuild.py): put before the lifted code in the exec container. Nothing
// here connects anywhere: every query library call is recorded, the SQL a builder would send is rebuilt from the call, and
// awaiting it gives sample rows. Statements go to globalThis.__codecop_sql (Prisma calls as `prisma:` lines, translated by
// CodeCop afterwards with the repository's schema).
const __cc = (() => {
  const LOG = () => (globalThis.__codecop_sql = globalThis.__codecop_sql || []);
  // a statement built after the code read the keys of a sample (an object whose fields no type told) is marked `~`: its
  // columns are not the code's, and it is never used
  let TAINT = false;
  const OUT = () => ({ push: (s) => LOG().push((TAINT ? '~' : '') + s) });
  let MODE = { args: 'full', rows: 'some' };
  const COL = Symbol('col'), TBL = Symbol('tbl'), SQLX = Symbol('sql');

  // ---- sample values: a stand-in for any value the code reads from a result or an unknown object -----------------
  function sample(depth = 0) {
    const t = function () {};
    return new Proxy(t, {
      get(_, k) {
        if (k === Symbol.toPrimitive) return (hint) => (hint === 'number' ? 1 : 'x');
        if (k === Symbol.iterator) return function* () { if (depth < 3) yield sample(depth + 1); };
        if (k === 'then' || k === 'toJSON' || k === '__cc_sample') return k === '__cc_sample' ? true : undefined;
        if (k === 'length') return 1;
        if (typeof k === 'symbol') return undefined;
        if (typeof Array.prototype[k] === 'function') return (...a) => Array.prototype[k].apply(depth < 3 ? [sample(depth + 1)] : [], a);
        const hint = byName(k);
        if (hint !== undefined) return hint;
        return depth < 6 ? sample(depth + 1) : 'x';
      },
      apply() { return sample(depth + 1); },
      construct() { return sample(depth + 1); },
      ownKeys() { TAINT = true; return ['prototype']; },
    });
  }
  // a field read from a sample row whose name says what it holds: a value a library call accepts (a time zone, a date)
  function byName(k) {
    if (MODE.ids === 'same' && /^id$|Id$|_id$/.test(k)) return '1';
    if (/time_?zone$|^tz$/i.test(k)) return 'UTC';
    if (/locale$|^lang(uage)?$/i.test(k)) return 'en-US';
    if (/currency$/i.test(k)) return 'USD';
    if (/(At|_at|Date|_date|^date|^time)$/.test(k)) return new Date(Date.UTC(2026, 0, 1));
    if (/(Minutes|Seconds|Ms|Count|count|Cents|cents|Days|days|Hours|hours)$/.test(k)) return 1;
    return undefined;
  }
  const rows = () => (MODE.rows === 'none' ? [] : [sample(1)]);
  const one = () => (MODE.rows === 'none' ? null : sample(1));
  const isSample = (v) => typeof v === 'function' && v.__cc_sample === true;

  // ---- any third-party name the lifted code uses that has no stand-in of its own --------------------------------
  function any(name, depth = 0) {
    const t = function () {};
    return new Proxy(t, {
      get(_, k) {
        if (k === 'then' || typeof k === 'symbol') return undefined;
        return depth < 6 ? any(name + '.' + String(k), depth + 1) : undefined;
      },
      apply(_, __, a) {
        for (const x of a) if (typeof x === 'function' && !x.__cc_client && !isSample(x)) { try { return x(client()); } catch (e) { return undefined; } }
        return depth < 6 ? any(name + '()', depth + 1) : undefined;
      },
      construct() { return any(name, depth + 1); },
    });
  }

  // ---- SQL text ------------------------------------------------------------------------------------------------------
  const q = (n) => '"' + String(n).replace(/"/g, '""') + '"';
  class Ctx { constructor() { this.n = 0; } param() { this.n += 1; return '$' + this.n; } }
  const chunk = (render) => {
    const c = { [SQLX]: render, as(a) { return chunk((x) => render(x) + ' as ' + q(a)); }, mapWith() { return c; },
      inlineParams() { return c; }, append(o) { return chunk((x) => render(x) + r(o, x)); }, getSQL() { return c; } };
    c.__cc_alias = (a) => chunk((x) => render(x) + ' as ' + q(a));
    return c;
  };
  function r(v, ctx, bare = false) {
    if (v === null) return 'null';
    if (v === undefined || isSample(v)) return ctx.param();
    if (v && v[SQLX]) return v[SQLX](ctx);
    if (v && v[COL]) return bare ? q(v[COL].name) : q(v[COL].table) + '.' + q(v[COL].name);
    if (v && v[TBL]) return q(v[TBL].name);
    if (v && v.__cc_sub) return '(' + v.__cc_sub(ctx) + ')';
    if (Array.isArray(v)) return v.length ? v.map((x) => r(x, ctx)).join(', ') : 'null';
    return ctx.param();
  }
  const bin = (op) => (a, b) => chunk((x) => r(a, x) + ' ' + op + ' ' + r(b, x));
  const un = (fmt) => (a) => chunk((x) => fmt.replace('?', r(a, x)));
  const join = (op) => (...cs) => {
    const ok = cs.filter((c) => c !== undefined && c !== null);
    if (!ok.length) return undefined;
    return chunk((x) => (ok.length === 1 ? r(ok[0], x) : '(' + ok.map((c) => r(c, x)).join(' ' + op + ' ') + ')'));
  };
  function sql(strings, ...vals) {
    return chunk((x) => strings.map((s, i) => s + (i < vals.length ? r(vals[i], x) : '')).join(''));
  }
  sql.raw = (s) => chunk(() => String(s));
  sql.empty = () => chunk(() => '');
  sql.identifier = (s) => chunk(() => q(s));
  sql.placeholder = () => chunk((x) => x.param());
  sql.param = () => chunk((x) => x.param());
  sql.join = (parts, sep) => chunk((x) => parts.map((p) => r(p, x)).join(sep ? r(sep, x) : ''));
  const agg = (f) => (c) => chunk((x) => f + '(' + (c === undefined ? '*' : r(c, x)) + ')');

  // ---- Drizzle: tables and columns ------------------------------------------------------------------------------------
  function column(type, name, opts) {
    const meta = { type, name: typeof name === 'string' ? name : '', notNull: false, hasDefault: /serial/.test(type), primary: false,
      values: opts && opts.enumValues };
    const self = new Proxy({ __cc_meta: meta }, {
      get(t, k) {
        if (k === '__cc_meta') return meta;
        if (k === 'then' || typeof k === 'symbol') return undefined;
        return (...a) => {
          if (k === 'notNull') meta.notNull = true;
          if (k === 'primaryKey') { meta.primary = true; meta.notNull = true; }
          if (/^(default|defaultNow|defaultRandom|\$default|\$defaultFn|generatedAlwaysAs|generatedAlwaysAsIdentity|generatedByDefaultAsIdentity)$/.test(k)) meta.hasDefault = true;
          if (k === 'array') meta.type += '[]';
          return self;
        };
      },
    });
    return self;
  }
  const colType = (type) => (name, opts) => column(type, typeof name === 'string' ? name : '', typeof name === 'object' ? name : opts);
  function table(name, cols, extra) {
    if (typeof cols === 'function') cols = cols(colTypes);
    const t = { [TBL]: { name, cols: {} } };
    for (const [key, c] of Object.entries(cols || {})) {
      const m = (c && c.__cc_meta) || { type: 'text', name: key };
      const meta = { ...m, name: m.name || key.replace(/[A-Z]/g, (l) => '_' + l.toLowerCase()), key, table: name };
      if (!m.name && !table.snake) meta.name = key;
      t[TBL].cols[key] = meta;
      t[key] = { [COL]: meta };
    }
    t.$inferInsert = undefined;
    t.$inferSelect = undefined;
    // the table's own builder methods (`pgTable(...).enableRLS()`): the same table; nothing else is read at import
    Object.defineProperty(t, 'enableRLS', { value: () => t, enumerable: false });
    return t;
  }
  table.snake = false;
  table.withRLS = (...a) => table(...a);
  const colTypes = {};
  for (const ty of ['serial', 'bigserial', 'smallserial', 'integer', 'smallint', 'bigint', 'numeric', 'decimal', 'real', 'doublePrecision',
    'text', 'varchar', 'char', 'uuid', 'boolean', 'timestamp', 'date', 'time', 'interval', 'json', 'jsonb', 'inet', 'cidr', 'macaddr',
    'bytea', 'customType', 'vector', 'point', 'line', 'geometry', 'int', 'tinyint', 'mediumint', 'datetime', 'float', 'double', 'blob']) colTypes[ty] = colType(ty);
  function pgEnum(name, values) { const f = (col) => column('enum', col, { enumValues: values }); f.enumValues = values; return f; }
  const NOOP = () => new Proxy(function () {}, { get: (t, k) => (k === 'then' || typeof k === 'symbol' ? undefined : NOOP()), apply: () => NOOP() });

  function sampleOf(meta) {
    const t = meta.type;
    if (meta.values && meta.values.length) return meta.values[0];
    if (/int|serial|numeric|decimal|real|double|float/.test(t)) return 1;
    if (t === 'boolean') return true;
    if (/timestamp|date|time/.test(t)) return new Date(Date.UTC(2026, 0, 1));
    if (/json/.test(t)) return {};
    if (t === 'uuid') return '00000000-0000-4000-8000-000000000001';
    return 'x';
  }
  function row(tbl, mode) {
    const out = {};
    const m = mode || MODE.args;
    for (const [key, meta] of Object.entries((tbl && tbl[TBL] && tbl[TBL].cols) || {})) {
      if (m === 'min' && (!meta.notNull || meta.hasDefault)) continue;
      if (meta.primary && meta.hasDefault) continue;      // a generated key: the database makes it
      out[key] = sampleOf(meta);
    }
    return out;
  }

  // ---- Drizzle: the query builder ----------------------------------------------------------------------------------
  function fieldsOf(fields, from, joins) {
    if (fields) {
      const flat = [];
      const walk = (o) => { for (const [k, v] of Object.entries(o)) { if (v && (v[COL] || v[SQLX] || v.__cc_sub)) flat.push([k, v]); else if (v && typeof v === 'object' && !v[TBL]) walk(v); } };
      walk(fields);
      return (x) => flat.map(([k, v]) => r(v, x)).join(', ');
    }
    const ts = [from, ...joins.map((j) => j.t)].filter((t) => t && t[TBL]);
    return (x) => ts.flatMap((t) => Object.values(t[TBL].cols).map((c) => q(t[TBL].name) + '.' + q(c.name))).join(', ') || '*';
  }
  function select(fields, distinct) {
    const s = { from: null, joins: [], where: undefined, group: [], having: undefined, order: [], limit: undefined, offset: undefined, lock: '' };
    const render = (x) => {
      let out = 'select ' + (distinct ? 'distinct ' : '') + fieldsOf(fields, s.from, s.joins)(x);
      if (s.from) out += ' from ' + (s.from.__cc_sub ? '(' + s.from.__cc_sub(x) + ') ' + q(s.from.__cc_alias || 'sq') : r(s.from, x));
      for (const j of s.joins) out += ' ' + j.kind + ' join ' + r(j.t, x) + (j.on ? ' on ' + r(j.on, x) : '');
      if (s.where) out += ' where ' + r(s.where, x);
      if (s.group.length) out += ' group by ' + s.group.map((g) => r(g, x)).join(', ');
      if (s.having) out += ' having ' + r(s.having, x);
      if (s.order.length) out += ' order by ' + s.order.map((g) => r(g, x)).join(', ');
      if (s.limit !== undefined) out += ' limit ' + r(s.limit, x);
      if (s.offset !== undefined) out += ' offset ' + r(s.offset, x);
      return out + s.lock;
    };
    const b = {
      __cc_sub: render,
      from(t) { s.from = t; return b; },
      where(c) { s.where = c; return b; },
      groupBy(...g) { s.group = g.flat(); return b; },
      having(c) { s.having = c; return b; },
      orderBy(...o) { s.order = o.flat().filter((v) => v !== undefined); return b; },
      limit(n) { s.limit = n; return b; },
      offset(n) { s.offset = n; return b; },
      for(m) { s.lock = ' for ' + m; return b; },
      $dynamic() { return b; },
      as(a) { const c = Object.assign(Object.create(b), { __cc_sub: render, __cc_alias: a }); return c; },
      toSQL() { return { sql: render(new Ctx()), params: [] }; },
      then(ok, bad) { OUT().push(render(new Ctx())); return Promise.resolve(rows()).then(ok, bad); },
      catch(f) { return b.then(undefined, f); },
      execute() { return b.then(); },
      prepare() { return b; },
    };
    for (const kind of ['inner', 'left', 'right', 'full', 'cross']) b[kind + 'Join'] = (t, on) => { s.joins.push({ kind, t, on }); return b; };
    return b;
  }
  function cols(tbl, obj, x) {
    const meta = tbl[TBL].cols;
    return Object.keys(obj).filter((k) => obj[k] !== undefined && meta[k]).map((k) => [meta[k], obj[k]]);
  }
  function returning(tbl, fields) {
    if (fields === undefined) return '';
    const f = fields || Object.fromEntries(Object.keys(tbl[TBL].cols).map((k) => [k, tbl[k]]));
    return (x) => ' returning ' + Object.values(f).map((v) => (v && v[COL] ? q(v[COL].name) : r(v, x))).join(', ');
  }
  function writer(render) {
    const w = {
      toSQL() { return { sql: render(new Ctx()), params: [] }; },
      then(ok, bad) { OUT().push(render(new Ctx())); return Promise.resolve(rows()).then(ok, bad); },
      catch(f) { return w.then(undefined, f); },
      execute() { return w.then(); },
      prepare() { return w; },
      $dynamic() { return w; },
    };
    return w;
  }
  function insert(tbl) {
    const s = { rows: [], conflict: '', ret: '' };
    const render = (x) => {
      const list = s.rows.length ? s.rows : [{}];
      const keys = [...new Set(list.flatMap((o) => cols(tbl, o).map(([m]) => m.key)))];
      if (!keys.length) return '~insert into ' + q(tbl[TBL].name) + ' default values';
      const metas = keys.map((k) => tbl[TBL].cols[k]);
      const vals = list.map((o) => '(' + metas.map((m) => (o[m.key] === undefined ? 'default' : r(o[m.key], x))).join(', ') + ')').join(', ');
      const c = typeof s.conflict === 'function' ? s.conflict(x) : s.conflict;
      return 'insert into ' + q(tbl[TBL].name) + ' (' + metas.map((m) => q(m.name)).join(', ') + ') values ' + vals + c + (s.ret ? s.ret(x) : '');
    };
    const w = writer(render);
    w.values = (v) => { s.rows = (Array.isArray(v) ? v : [v]).filter((o) => o && typeof o === 'object'); return w; };
    w.returning = (f) => { s.ret = returning(tbl, f || null); return w; };
    const target = (t, x) => (t ? ' (' + (Array.isArray(t) ? t : [t]).map((c) => r(c, x, true)).join(', ') + ')' : '');
    w.onConflictDoNothing = (o) => { s.conflict = (x) => ' on conflict' + target(o && o.target, x) + ' do nothing'; return w; };
    w.onConflictDoUpdate = (o) => {
      s.conflict = (x) => ' on conflict' + target(o.target, x) + ' do update set ' +
        cols(tbl, o.set || {}).map(([m, v]) => q(m.name) + ' = ' + r(v, x)).join(', ') + (o.where || o.setWhere ? ' where ' + r(o.where || o.setWhere, x) : '');
      return w;
    };
    w.onDuplicateKeyUpdate = (o) => { s.conflict = (x) => ' on duplicate key update ' + cols(tbl, o.set || {}).map(([m, v]) => q(m.name) + ' = ' + r(v, x)).join(', '); return w; };
    return w;
  }
  function update(tbl) {
    const s = { set: {}, where: undefined, ret: '' };
    const render = (x) => (cols(tbl, s.set).length ? '' : '~') + 'update ' + q(tbl[TBL].name) + ' set ' + cols(tbl, s.set).map(([m, v]) => q(m.name) + ' = ' + r(v, x)).join(', ') +
      (s.where ? ' where ' + r(s.where, x) : '') + (s.ret ? s.ret(x) : '');
    const w = writer(render);
    w.set = (o) => { s.set = o || {}; return w; };
    w.where = (c) => { s.where = c; return w; };
    w.returning = (f) => { s.ret = returning(tbl, f || null); return w; };
    return w;
  }
  function del(tbl) {
    const s = { where: undefined, ret: '' };
    const render = (x) => 'delete from ' + q(tbl[TBL].name) + (s.where ? ' where ' + r(s.where, x) : '') + (s.ret ? s.ret(x) : '');
    const w = writer(render);
    w.where = (c) => { s.where = c; return w; };
    w.returning = (f) => { s.ret = returning(tbl, f || null); return w; };
    return w;
  }
  const drizzleDb = () => {
    const db = {
      select: (f) => select(f, false), selectDistinct: (f) => select(f, true),
      insert, update, delete: del,
      execute: (c) => { OUT().push(r(c, new Ctx())); return Promise.resolve(MODE.rows === 'none' ? { rows: [] } : Object.assign(rows(), { rows: rows() })); },
      transaction: async (fn) => fn(db),
      batch: async (list) => Promise.all(list),
      $count: (t, w) => chunk((x) => '(select count(*) from ' + r(t, x) + (w ? ' where ' + r(w, x) : '') + ')'),
      $with: () => ({ as: (b) => b }),
      with: () => db,
      query: new Proxy({}, { get: () => ({ findMany: async () => rows(), findFirst: async () => one() }) }),
    };
    return db;
  };
  const drizzle = {
    eq: bin('='), ne: bin('<>'), gt: bin('>'), gte: bin('>='), lt: bin('<'), lte: bin('<='),
    like: bin('like'), ilike: bin('ilike'), notLike: bin('not like'), notIlike: bin('not ilike'),
    isNull: un('? is null'), isNotNull: un('? is not null'), not: un('not (?)'), exists: un('exists ?'), notExists: un('not exists ?'),
    asc: un('? asc'), desc: un('? desc'),
    inArray: (a, b) => chunk((x) => r(a, x) + ' in (' + r(b, x) + ')'), notInArray: (a, b) => chunk((x) => r(a, x) + ' not in (' + r(b, x) + ')'),
    between: (a, lo, hi) => chunk((x) => r(a, x) + ' between ' + r(lo, x) + ' and ' + r(hi, x)),
    notBetween: (a, lo, hi) => chunk((x) => r(a, x) + ' not between ' + r(lo, x) + ' and ' + r(hi, x)),
    arrayContains: bin('@>'), arrayContained: bin('<@'), arrayOverlaps: bin('&&'),
    and: join('and'), or: join('or'), sql,
    count: agg('count'), countDistinct: (c) => chunk((x) => 'count(distinct ' + r(c, x) + ')'), sum: agg('sum'), avg: agg('avg'), min: agg('min'), max: agg('max'),
    getTableColumns: (t) => Object.fromEntries(Object.keys((t && t[TBL] && t[TBL].cols) || {}).map((k) => [k, t[k]])),
    getTableName: (t) => t[TBL].name,
    pgTable: table, mysqlTable: table, sqliteTable: table, pgTableCreator: () => table, pgSchema: () => ({ table, enum: pgEnum }),
    pgEnum, alias: (t, a) => t, relations: () => ({}),
    index: NOOP, uniqueIndex: NOOP, primaryKey: NOOP, foreignKey: NOOP, check: NOOP, unique: NOOP,
    drizzle: () => drizzleDb(),
    ...colTypes,
  };

  // ---- Prisma: the call and its arguments, recorded ------------------------------------------------------------------
  const PRISMA_OPS = new Set(['findMany', 'findFirst', 'findFirstOrThrow', 'findUnique', 'findUniqueOrThrow', 'create', 'createMany',
    'createManyAndReturn', 'update', 'updateMany', 'updateManyAndReturn', 'upsert', 'delete', 'deleteMany', 'count', 'aggregate', 'groupBy']);
  // values become `vN` slots; a boolean of `include` / `select` / `_count` stays (it picks relations and columns)
  // values become `vN` slots; a boolean of `include` / `select` / `_count` stays (it picks relations and columns). Under
  // `data`, an object with no Prisma operator key is a JSON value, one slot.
  const WRITE_OPS = /^(set|increment|decrement|multiply|divide|push|unset|create|createMany|connect|connectOrCreate|disconnect|upsert|update|updateMany|delete|deleteMany)$/;
  // `ctx`: '' (call options), 'row' (a data object: its keys are fields), 'field' (a field's value), 'where'
  function argText(v, n, depth = 0, ctx = '') {
    const slot = () => 'v' + (++n.i);
    if (v === null) return 'null';
    if (depth > 8) return slot();
    if (Array.isArray(v)) return ctx === 'field' ? slot() : '[' + v.map((x) => argText(x, n, depth + 1, ctx)).join(', ') + ']';
    if (v && typeof v === 'object' && !(v instanceof Date) && Object.getPrototypeOf(v) === Object.prototype) {
      const ks = Object.keys(v).filter((k) => v[k] !== undefined);
      if (ctx === 'field' && !ks.some((k) => WRITE_OPS.test(k))) return slot();        // a JSON value
      const child = (k) => {
        if (ctx === 'row') return 'field';
        if (ctx === 'field') return /^(create|createMany|update|upsert|connectOrCreate)$/.test(k) ? 'row' : /^(connect|disconnect|delete|where)$/.test(k) ? 'where' : 'field';
        if (/^(data|create|update)$/.test(k)) return 'row';
        if (/^(where|having|cursor)$/.test(k) || ctx === 'where') return 'where';
        return '';
      };
      return '{' + ks.map((k) => (/^[A-Za-z_$][\w$]*$/.test(k) ? k : JSON.stringify(k)) + ': ' + argText(v[k], n, depth + 1, child(k))).join(', ') + '}';
    }
    if (typeof v === 'boolean' && !ctx) return String(v);
    if (typeof v === 'string' && n.lit && /^[A-Z][A-Z0-9_]*$/.test(v)) return JSON.stringify(v);
    return slot();
  }
  function prismaCall(model, op, args) {
    const n = { i: 0, lit: true };
    OUT().push('prisma:' + model + '.' + op + '(' + args.filter((a) => a !== undefined).map((a) => argText(a, n)).join(', ') + ')');
    if (op === 'count') return Promise.resolve(MODE.rows === 'none' ? 0 : 1);
    if (/^(findMany|createManyAndReturn|updateManyAndReturn|groupBy)$/.test(op)) return Promise.resolve(rows());
    if (/^(createMany|updateMany|deleteMany)$/.test(op)) return Promise.resolve({ count: MODE.rows === 'none' ? 0 : 1 });
    if (/^find/.test(op)) return Promise.resolve(one());
    return Promise.resolve(sample(1));
  }

  // ---- the client handed to the code: a Drizzle database, a Prisma client or any injected service ---------------------
  let LIB = '';
  function client(path = [], depth = 0) {
    if (LIB === 'drizzle' && !path.length) return Object.assign(drizzleDb(), { __cc_client: true });
    const t = function () {};
    return new Proxy(t, {
      get(_, k) {
        if (k === '__cc_client') return true;
        if (k === 'then' || typeof k === 'symbol') return undefined;
        return depth < 8 ? client([...path, String(k)], depth + 1) : undefined;
      },
      apply(_, __, a) {
        const op = path[path.length - 1], model = path[path.length - 2];
        if (LIB === 'prisma' && PRISMA_OPS.has(op) && model && !model.startsWith('$')) return prismaCall(model, op, a);
        if (op === '$queryRaw' || op === '$executeRaw' || op === '$queryRawUnsafe' || op === '$executeRawUnsafe') return Promise.resolve(rows());
        for (const x of a) if (typeof x === 'function' && !x.__cc_client && !isSample(x)) return x(client());
        if (op === '$transaction' && Array.isArray(a[0])) return Promise.all(a[0]);
        return Promise.resolve(MODE.rows === 'none' ? null : sample(1));
      },
      construct() { return client(path, depth + 1); },
    });
  }

  // ---- zod: schemas as data, for sample inputs -----------------------------------------------------------------------
  function zs(kind, extra = {}) {
    const s = { __cc_zod: true, kind, opt: false, def: false, ...extra };
    const self = new Proxy(s, {
      get(t, k) {
        if (k === '__cc_zod' || k === 'kind' || k === 'fields' || k === 'values' || k === 'value' || k === 'item' || k === 'opt' || k === 'def') return t[k];
        if (k === 'then' || typeof k === 'symbol') return undefined;
        if (k === 'shape') return t.fields || {};
        if (k === 'optional' || k === 'nullish') return () => zs(t.kind, { ...t, opt: true });
        if (k === 'default' || k === 'catch' || k === 'prefault') return () => zs(t.kind, { ...t, def: true });
        if (k === 'partial') return (mask) => zs('object', { ...t, fields: mapFields(t.fields, (f, n) => (!mask || mask[n] ? zs(f.kind, { ...f, opt: true }) : f)) });
        if (k === 'required') return (mask) => zs('object', { ...t, fields: mapFields(t.fields, (f, n) => (!mask || mask[n] ? zs(f.kind, { ...f, opt: false }) : f)) });
        if (k === 'pick') return (mask) => zs('object', { ...t, fields: Object.fromEntries(Object.entries(t.fields || {}).filter(([n]) => mask[n])) });
        if (k === 'omit') return (mask) => zs('object', { ...t, fields: Object.fromEntries(Object.entries(t.fields || {}).filter(([n]) => !mask[n])) });
        if (k === 'extend' || k === 'merge' || k === 'safeExtend') return (o) => zs('object', { ...t, fields: { ...(t.fields || {}), ...((o && o.__cc_zod ? o.fields : o) || {}) } });
        if (k === 'array') return () => zs('array', { item: self });
        if (k === 'element') return t.item;
        if (k === 'parse') return (v) => v;
        if (k === 'safeParse') return (v) => ({ success: true, data: v });
        if (k === 'int' || k === 'positive' || k === 'nonnegative') return () => zs(t.kind === 'string' ? t.kind : 'number', { ...t });
        return () => self;
      },
    });
    return self;
  }
  const mapFields = (fs, f) => Object.fromEntries(Object.entries(fs || {}).map(([n, v]) => [n, f(v, n)]));
  const z = new Proxy({}, {
    get(_, k) {
      if (k === 'object' || k === 'strictObject' || k === 'looseObject') return (fields) => zs('object', { fields: fields || {} });
      if (k === 'array') return (item) => zs('array', { item });
      if (k === 'enum' || k === 'nativeEnum') return (vals) => zs('enum', { values: Array.isArray(vals) ? vals : Object.values(vals || {}) });
      if (k === 'literal') return (v) => zs('literal', { value: v });
      if (k === 'union' || k === 'discriminatedUnion') return (...a) => { const opts = a.find(Array.isArray) || []; return opts[0] || zs('unknown'); };
      if (k === 'coerce') return z;
      if (k === 'infer' || k === 'input' || k === 'output') return undefined;
      if (typeof k === 'symbol' || k === 'then') return undefined;
      return ns(String(k));
    },
  });
  // `z.string()`, and the namespaces of zod 4 (`z.iso.date()`, `z.string.email`): callable at any depth
  const ns = (name) => new Proxy(function () { return zs(name); }, {
    get(_, k) { return k === 'then' || typeof k === 'symbol' ? undefined : ns(String(k)); },
  });
  function zsample(s, mode, depth = 0) {
    if (!s || !s.__cc_zod) return 'x';
    const m = mode || MODE.args;
    switch (s.kind) {
      case 'object': {
        const out = {};
        for (const [n, f] of Object.entries(s.fields || {})) {
          if (m === 'min' && f && f.__cc_zod && f.opt && !f.def) continue;
          out[n] = zsample(f, m, depth + 1);
        }
        return out;
      }
      case 'array': return depth < 4 ? [zsample(s.item, m, depth + 1)] : [];
      case 'enum': return (s.values || ['x'])[0];
      case 'literal': return s.value;
      case 'number': case 'int': case 'bigint': case 'float': case 'positive': return 1;
      case 'boolean': case 'stringbool': return true;
      case 'date': return new Date(Date.UTC(2026, 0, 1));
      case 'uuid': case 'guid': return '00000000-0000-4000-8000-000000000001';
      case 'email': return 'a@example.com';
      case 'iso': case 'datetime': return '2026-01-01T00:00:00Z';
      default: return 'x';
    }
  }

  const pick = (o, keys, keep) => (o && typeof o === 'object' && !isSample(o)
    ? Object.fromEntries(Object.entries(o).filter(([k]) => keys.includes(k) === keep)) : o);
  return { any, client, sample, row, pick, zsample, drizzle, z, setMode(m, lib) { MODE = { ...MODE, ids: '', ...m }; LIB = lib || LIB; TAINT = false; } };
})();
