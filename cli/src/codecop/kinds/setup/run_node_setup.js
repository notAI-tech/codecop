// CodeCop's Node harness of the setup kind: one JSON request on stdin, one JSON line on stdout. It builds a stand-in of
// the same shape (a schema of the same property count and depth, an Intl formatter of the same class, a template of the
// same length and tag counts, a generated file of the same size) `calls` times on every call against once, runs
// interleaved. Nothing of the repository is loaded or run, and nothing it holds is an input.
//
// ops:
//   version {lib}
//   setup   {what, shape, lib, calls, runs, seed}  ->  {calls, runs, same, compared, per_call: {ms: [], peak_bytes}, once: {...}}
//           a file: parsed once, one fs.statSync per call so a change is seen. Outputs are compared outside the timing.
'use strict';
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { performance } = require('perf_hooks');

function out(v) { process.stdout.write(JSON.stringify(v) + '\n'); }

function rng(seed) {
  let s = (seed >>> 0) || 1;
  return () => { s ^= s << 13; s >>>= 0; s ^= s >>> 17; s ^= s << 5; s >>>= 0; return s / 4294967296; };
}

const WORDS = 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu'.split(' ');

function jsonText(size, r) {
  const parts = [];
  let n = 2, i = 0;
  while (n < size) {
    const rec = { id: i, name: WORDS[Math.floor(r() * WORDS.length)] + '-' + i, value: Math.round(r() * 1e6) / 100, ok: r() > 0.5,
      tags: [WORDS[i % WORDS.length], WORDS[(i * 7) % WORDS.length]] };
    const s = JSON.stringify(rec);
    parts.push(s);
    n += s.length + 1;
    i += 1;
  }
  return '[' + parts.join(',') + ']';
}

function yamlText(size, r) {
  const parts = [];
  let n = 0, i = 0;
  while (n < size) {
    const s = `- id: ${i}\n  name: ${WORDS[Math.floor(r() * WORDS.length)]}-${i}\n  value: ${Math.round(r() * 1e6) / 100}\n  ok: ${r() > 0.5}\n`;
    parts.push(s);
    n += s.length;
    i += 1;
  }
  return parts.join('');
}

// a schema of `props` properties spread over `depth` nested objects, in each library's own words
const KINDS = ['string', 'number', 'boolean', 'strings'];
function layout(props, depth) {
  const per = Math.max(1, Math.ceil(props / depth));
  return Array.from({ length: depth }, (_, d) => Math.max(1, Math.min(per, props - d * per)));
}
function instance(shape, i) {
  const counts = layout(shape.props || 1, shape.depth || 1);
  const level = (d) => {
    const o = {};
    for (let k = 0; k < counts[d]; k++) {
      const kind = KINDS[k % KINDS.length];
      o['p' + k] = kind === 'string' ? 'v' + i : kind === 'number' ? i + k : kind === 'boolean' ? (i + k) % 2 === 0 : ['a' + i, 'b' + k];
    }
    if (d + 1 < counts.length) o.child = level(d + 1);
    return o;
  };
  return level(0);
}
function zodSchema(z, shape) {
  const counts = layout(shape.props || 1, shape.depth || 1);
  const level = (d) => {
    const o = {};
    for (let k = 0; k < counts[d]; k++) {
      const kind = KINDS[k % KINDS.length];
      o['p' + k] = kind === 'string' ? z.string().min(1) : kind === 'number' ? z.number() : kind === 'boolean' ? z.boolean() : z.array(z.string());
    }
    if (d + 1 < counts.length) o.child = level(d + 1);
    return z.object(o);
  };
  return level(0);
}
function joiSchema(Joi, shape) {
  const counts = layout(shape.props || 1, shape.depth || 1);
  const level = (d) => {
    const o = {};
    for (let k = 0; k < counts[d]; k++) {
      const kind = KINDS[k % KINDS.length];
      o['p' + k] = kind === 'string' ? Joi.string().min(1) : kind === 'number' ? Joi.number() : kind === 'boolean' ? Joi.boolean() : Joi.array().items(Joi.string());
    }
    if (d + 1 < counts.length) o.child = level(d + 1);
    return Joi.object(o);
  };
  return level(0);
}
function jsonSchema(shape) {
  const counts = layout(shape.props || 1, shape.depth || 1);
  const level = (d) => {
    const properties = {};
    for (let k = 0; k < counts[d]; k++) {
      const kind = KINDS[k % KINDS.length];
      properties['p' + k] = kind === 'strings' ? { type: 'array', items: { type: 'string' } } : { type: kind, ...(kind === 'string' ? { minLength: 1 } : {}) };
    }
    if (d + 1 < counts.length) properties.child = level(d + 1);
    return { type: 'object', properties, required: Object.keys(properties) };
  };
  return level(0);
}

function templateText(shape, kind) {
  const vars = Math.max(1, shape.vars || 1), blocks = shape.blocks || 0, chars = shape.chars || 40;
  const parts = [];
  for (let k = 0; k < vars; k++) parts.push(kind === 'ejs' ? `<%= v${k} %>` : `{{v${k}}}`);
  for (let k = 0; k < blocks; k++) {
    parts.push(kind === 'ejs' ? `<% rows${k}.forEach(function (x) { %><%= x %>,<% }) %>` : `{{#each rows${k}}}{{this}},{{/each}}`);
  }
  let text = parts.join(' ');
  let i = 0;
  while (text.length < chars) { text += ' ' + WORDS[i % WORDS.length]; i += 1; }
  return text;
}
function templateVars(shape, i) {
  const o = {};
  for (let k = 0; k < Math.max(1, shape.vars || 1); k++) o['v' + k] = 'value ' + i;
  for (let k = 0; k < (shape.blocks || 0); k++) o['rows' + k] = [i, i + 1];
  return o;
}

const INTL_OPTIONS = {
  NumberFormat: { style: 'currency', currency: 'USD' }, DateTimeFormat: { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' },
  Collator: { sensitivity: 'base', numeric: true }, PluralRules: { type: 'ordinal' }, RelativeTimeFormat: { numeric: 'auto' },
  ListFormat: { style: 'long', type: 'conjunction' }, Segmenter: { granularity: 'word' }, DisplayNames: { type: 'region' },
};
function intlUse(cls, f, i) {
  switch (cls) {
    case 'NumberFormat': return f.format(1234.5 + i);
    case 'DateTimeFormat': return f.format(new Date(1.6e12 + i * 86400000));
    case 'Collator': return f.compare('item ' + i, 'item 10');
    case 'PluralRules': return f.select(i);
    case 'RelativeTimeFormat': return f.format(-i, 'day');
    case 'ListFormat': return f.format(['a', 'b', String(i)]);
    case 'Segmenter': return Array.from(f.segment('hello wide world ' + i)).length;
    default: return f.of('US');
  }
}

function plan(r) {
  const what = r.what, shape = r.shape || {}, seed = r.seed || 1;
  if (what.startsWith('intl.')) {
    const cls = shape.cls || what.slice(5);
    const opts = cls === 'DisplayNames' || shape.options ? INTL_OPTIONS[cls] : (cls === 'DateTimeFormat' ? { timeZone: 'UTC' } : undefined);
    return { build: () => new Intl[cls]('en-US', opts), use: (f, i) => intlUse(cls, f, i) };
  }
  if (what === 'zod.object') {
    const zod = require('zod');
    const z = zod.z || zod;
    return { build: () => zodSchema(z, shape), use: (s, i) => s.safeParse(instance(shape, i)) };
  }
  if (what === 'joi.object') {
    const Joi = require('joi');
    return { build: () => joiSchema(Joi, shape), use: (s, i) => s.validate(instance(shape, i)).value };
  }
  if (what === 'ajv.compile') {
    const A = require('ajv');
    const Ajv = A.default || A;
    const shared = new Ajv();
    const constant = jsonSchema(shape);
    // as written: a new Ajv per call, or a schema literal per call on a shared instance (a new object each time), or the
    // same schema object on a shared instance (Ajv's cache answers: measured as it is)
    const build = () => (shape.new_instance ? new Ajv() : shared).compile(shape.schema === 'const' ? constant : jsonSchema(shape));
    return { build, use: (v, i) => [v(instance(shape, i)), (v.errors || []).length] };
  }
  if (what === 'handlebars.compile') {
    const H = require('handlebars');
    const text = templateText(shape, 'handlebars');
    return { build: () => H.compile(text), use: (t, i) => t(templateVars(shape, i)) };
  }
  if (what === 'ejs.compile') {
    const ejs = require('ejs');
    const text = templateText(shape, 'ejs');
    return { build: () => ejs.compile(text), use: (t, i) => t(templateVars(shape, i)) };
  }
  if (what === 'file.json' || what === 'file.yaml') {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'codecop-setup-'));
    const file = path.join(dir, what === 'file.json' ? 'config.json' : 'config.yaml');
    const size = shape.bytes || 1000;
    fs.writeFileSync(file, what === 'file.json' ? jsonText(size, rng(seed)) : yamlText(size, rng(seed)));
    let parse = JSON.parse;
    if (what === 'file.yaml') {
      const y = require(r.lib || 'js-yaml');
      parse = y.load || y.parse;
    }
    return { build: () => parse(fs.readFileSync(file, 'utf8')), use: (o) => o, stat: () => { const s = fs.statSync(file); return s.mtimeMs + ':' + s.size; },
      done: () => fs.rmSync(dir, { recursive: true, force: true }) };
  }
  throw new Error('no replay for ' + what);
}

function hash(v) { return crypto.createHash('sha256').update(JSON.stringify(v === undefined ? null : v)).digest('hex'); }

function setup(r) {
  const p = plan(r);
  const N = r.calls, runs = r.runs;
  const cache = {};
  const perCall = (i) => p.use(p.build(), i);
  const once = (i) => {
    if (p.stat) {
      const key = p.stat();          // the fix sees a changed file: one stat per call
      if (cache.key !== key) { cache.key = key; cache.obj = p.build(); }
    } else if (!('obj' in cache)) cache.obj = p.build();
    return p.use(cache.obj, i);
  };
  // the same outputs, compared outside the timing
  const compared = Math.min(N, 50);
  let same = true;
  for (let i = 0; i < compared; i++) if (hash(perCall(i)) !== hash(once(i))) same = false;
  const sides = { per_call: { ms: [], fn: perCall }, once: { ms: [], fn: once } };
  for (let k = 0; k < runs; k++) {
    for (const side of ['per_call', 'once']) {
      const fn = sides[side].fn;
      const t = performance.now();
      for (let i = 0; i < N; i++) fn(i);
      sides[side].ms.push((performance.now() - t) / N);
    }
  }
  const peak = (fn) => { const a = process.memoryUsage().heapUsed; fn(0); const d = process.memoryUsage().heapUsed - a; return d > 0 ? d : null; };
  const res = { calls: N, runs, same, compared, per_call: { ms: sides.per_call.ms, peak_bytes: peak(perCall) },
    once: { ms: sides.once.ms, peak_bytes: peak(once) } };
  if (p.done) p.done();
  out(res);
}

let input = '';
process.stdin.on('data', (d) => { input += d; });
process.stdin.on('end', () => {
  const r = JSON.parse(input || '{}');
  try {
    if (r.op === 'version') {
      const libs = {};
      if (r.lib) { try { libs[r.lib] = require(r.lib + '/package.json').version; } catch (e) { require(r.lib); libs[r.lib] = '?'; } }
      out({ node: process.versions.node, icu: process.versions.icu || '', libs });
    } else if (r.op === 'setup') setup(r);
    else out({ error: 'unknown op ' + r.op });
  } catch (e) { out({ error: String(e && e.message || e) }); }
});
