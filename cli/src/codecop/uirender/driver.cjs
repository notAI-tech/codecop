'use strict';
// The render job, inside the render container (codecop/uirender/run.py starts it): no network, a read-only root, not root.
// Starts a component harness (Vite, the repository's real component) or the app's own dev server, opens each target page
// at each width and theme the job names, runs the generic checks per interactive element and the agent's probe scripts,
// and prints everything it wrote (a tar.gz, base64) between two lines that carry the job's nonce.
const fs = require('fs'), path = require('path'), cp = require('child_process'), { pathToFileURL } = require('url');
const IN = '/tmp/in', OUT = '/tmp/out';
const job = JSON.parse(fs.readFileSync(path.join(IN, 'job.json'), 'utf8'));
const S = job.settings;
fs.mkdirSync(OUT, { recursive: true });
let T = '';            // the target being rendered: its files go to OUT/<target>/
const tdir = f => path.join(OUT, T, f);
const logs = [];
const log = (...a) => { const s = a.map(x => typeof x === 'string' ? x : JSON.stringify(x)).join(' '); logs.push(s); process.stderr.write(s + '\n'); };
const result = { targets: [], setup: { ok: false, reason: '', detail: '' }, timings: {} };
const t0 = Date.now();
let server = null, browser = null, finished = false;
const sleep = ms => new Promise(r => setTimeout(r, ms));

function finish(reason, detail) {
  if (finished) return; finished = true;
  if (reason === 'timeout' && result.setup.ok) {
    // the job ran out of time after setup: the targets that finished keep their results; the one being rendered and
    // those not started are "timeout" (run.py), so one slow target does not lose the others
    result.timed_out = true;
    for (const tr of result.targets) if (!tr.done) { tr.state = 'not_rendered'; tr.reason = 'timeout'; tr.detail = String(detail || '').slice(0, 3000); }
  } else if (reason) { result.setup.ok = false; result.setup.reason = result.setup.reason || reason; result.setup.detail = result.setup.detail || String(detail || '').slice(0, 3000); }
  result.timings.total_ms = Date.now() - t0;
  try { fs.writeFileSync(OUT + '/result.json', JSON.stringify(result, null, 1)); } catch (e) { process.stderr.write(String(e)); }
  try { fs.writeFileSync(OUT + '/log.txt', logs.slice(-300).join('\n') + '\n' + serverLog.slice(-8000)); } catch (e) { }
  try { if (server && server.kill) server.kill('SIGKILL'); } catch (e) { }
  let b64 = '';
  try { b64 = cp.execFileSync('tar', ['-czf', '-', '-C', OUT, '.'], { maxBuffer: 512 << 20 }).toString('base64'); } catch (e) { process.stderr.write('tar ' + e); }
  process.stdout.write('\n' + job.nonce + 'BEGIN\n');
  // long lines: a journald log driver (podman's default) rate-limits by lines and drops the rest of a large result; 8000
  // stays under Docker's 16 KB split of one log line and journald's line limit
  for (let i = 0; i < b64.length; i += 8000) process.stdout.write(b64.slice(i, i + 8000) + '\n');
  process.stdout.write(job.nonce + 'END\n', () => process.exit(0));
}
setTimeout(() => finish('timeout', 'the render job ran out of time (' + S.timeout_s + ' s)'), S.timeout_s * 1000);
process.on('uncaughtException', e => { log('uncaught', String(e && e.stack || e).slice(0, 1500)); });
process.on('unhandledRejection', e => { log('unhandled', String(e && e.stack || e).slice(0, 1500)); });

// ---- resolving packages: the repository's own first, then the image's (/opt/codecop) ---------------------------------
function pkgDir(name, bases) {
  for (const b of bases) { const d = path.join(b, 'node_modules', name); if (fs.existsSync(path.join(d, 'package.json'))) return d; }
  return '';
}
function esmEntry(dir) {
  const pj = JSON.parse(fs.readFileSync(path.join(dir, 'package.json'), 'utf8'));
  let e = pj.exports && (pj.exports['.'] !== undefined ? pj.exports['.'] : pj.exports);
  const pick = x => typeof x === 'string' ? x : x && (pick(x.import) || pick(x.node) || pick(x.default) || pick(x.require));
  return path.join(dir, pick(e) || pj.module || pj.main || 'index.js');
}
const importPkg = async (name, bases) => { const d = pkgDir(name, bases); if (!d) return null; const m = await import(pathToFileURL(esmEntry(d)).href); return m.default || m; };
function readJson(p) { try { return JSON.parse(fs.readFileSync(p, 'utf8')); } catch (e) { return null; } }
function postcssConfig(app, pj) {
  return Boolean(pj.postcss) || fs.readdirSync(app).some(f => /^(postcss\.config\.(c|m)?(j|t)s|\.postcssrc(\.(json|ya?ml|(c|m)?(j|t)s))?)$/.test(f));
}
// Tailwind 4 that no Vite plugin and no PostCSS config builds (Next's Tailwind plugin): its stylesheet would load as
// written and every page render unstyled. Compiled here with the app's own @tailwindcss/node and oxide scanner, found
// beside whichever Tailwind integration the app installed (a pnpm tree keeps them out of the top node_modules).
async function tailwind4(app, root) {
  const bases = [app, root, path.join(app, 'node_modules', '.pnpm'), path.join(root, 'node_modules', '.pnpm')];
  for (const n of ['@tailwindcss/turbopack', '@tailwindcss/postcss', '@tailwindcss/webpack', '@tailwindcss/cli']) {
    const d = pkgDir(n, [app, root]);
    if (d) { try { bases.push(path.resolve(fs.realpathSync(d), '..', '..', '..')); } catch (e) { /* not a link */ } }
  }
  let node, oxide;
  try { node = await importPkg('@tailwindcss/node', bases); oxide = await importPkg('@tailwindcss/oxide', bases); }
  catch (e) { log('harness: Tailwind 4 not compiled:', String(e && e.message || e).slice(0, 200)); return null; }
  if (!node || typeof node.compile !== 'function' || !oxide || typeof oxide.Scanner !== 'function') {
    log('harness: Tailwind 4 not compiled: @tailwindcss/node or @tailwindcss/oxide is not installed'); return null;
  }
  log('harness: Tailwind 4 compiled with the app\'s @tailwindcss/node');
  return { name: 'codecop-tailwind4', enforce: 'pre', async transform(code, id) {
    const file = id.split('?')[0];
    if (!file.endsWith('.css') || !/@import\s+["']tailwindcss["']/.test(code)) return null;
    const c = await node.compile(code, { base: path.dirname(file), from: file, onDependency: () => {} });
    const sources = (c.root === 'none' ? [] : c.root === null ? [{ base: app, pattern: '**/*', negated: false }]
      : [{ ...c.root, negated: false }]).concat(c.sources || []);
    return { code: c.build(new oxide.Scanner({ sources }).scan()), map: null };
  } };
}
function readJsonc(p) {
  try {
    const t = fs.readFileSync(p, 'utf8').replace(/("(?:\\.|[^"\\])*")|\/\*[\s\S]*?\*\/|\/\/[^\n]*/g, (m, s) => s || '').replace(/,(\s*[}\]])/g, '$1');
    return JSON.parse(t);
  } catch (e) { return null; }
}

// ---- the component harness -----------------------------------------------------------------------------------------
const STUBS = {
  'next/navigation': "const r={push(){},replace(){},refresh(){},back(){},forward(){},prefetch(){}};export const useRouter=()=>r;export const usePathname=()=>'/';export const useSearchParams=()=>new URLSearchParams();export const useParams=()=>({});export const useSelectedLayoutSegment=()=>null;export const useSelectedLayoutSegments=()=>[];export const redirect=()=>{};export const notFound=()=>{};export const permanentRedirect=()=>{};",
  'next/router': "export const useRouter=()=>({push(){},replace(){},back(){},prefetch:async()=>{},pathname:'/',query:{},asPath:'/',events:{on(){},off(){}}});export default {push(){}};",
  'next/link': "import React from 'react';const L=React.forwardRef(({href,prefetch,replace,scroll,shallow,passHref,legacyBehavior,locale,...p},ref)=>React.createElement('a',{ref,href:typeof href==='string'?href:(href&&href.pathname)||'#',...p}));export default L;",
  'next/image': "import React from 'react';const I=React.forwardRef(({src,fill,priority,quality,placeholder,blurDataURL,loader,unoptimized,...p},ref)=>React.createElement('img',{ref,src:typeof src==='string'?src:src&&src.src,...p}));export default I;",
  'next/dynamic': "import React from 'react';export default function dynamic(load){const C=React.lazy(async()=>{const m=await (typeof load==='function'?load():load);return {default:m.default||m}});return p=>React.createElement(React.Suspense,{fallback:null},React.createElement(C,p));}",
  'next-auth/react': "export const useSession=()=>({data:null,status:'unauthenticated',update:async()=>null});export const signIn=async()=>{};export const signOut=async()=>{};export const SessionProvider=({children})=>children;export const getSession=async()=>null;",
  'server-only': 'export {};',
};

async function startHarness(h) {
  const app = job.app, root = job.root;
  const dir = path.join(app, '.codecop-harness');
  fs.rmSync(dir, { recursive: true, force: true }); fs.mkdirSync(path.join(dir, 'stubs'), { recursive: true });
  const stubs = h.no_stubs ? {} : { ...STUBS, ...(h.stubs || {}) };
  const alias = [];
  for (const [mod, code] of Object.entries(stubs)) {
    const f = path.join(dir, 'stubs', mod.replace(/[^A-Za-z0-9]+/g, '_') + '.jsx'); fs.writeFileSync(f, code);
    alias.push({ find: new RegExp('^' + mod.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&') + '$'), replacement: f });
  }
  for (const a of h.aliases || []) {    // {find: "@/", replacement: "src/"} (relative to the app) or {find, replacement, regex: true}
    const rep = a.replacement.startsWith('/') ? a.replacement : path.join(a.root === 'repo' ? root : app, a.replacement) + (a.replacement.endsWith('/') ? '/' : '');
    alias.push({ find: a.regex ? new RegExp(a.find) : a.find, replacement: rep });
  }
  // path aliases from tsconfig/jsconfig `paths`, following `extends` (relative) and `references` (the Vite template keeps
  // them in tsconfig.app.json, referenced from a tsconfig.json with no options); the first config to name a key wins
  const seenCfg = new Set(), seenKey = new Set();
  const addPaths = (file, depth) => {
    if (depth > 4 || seenCfg.has(file)) return; seenCfg.add(file);
    const tsc = readJsonc(file); if (!tsc) return;
    const dir = path.dirname(file), co = tsc.compilerOptions || {}, baseUrl = path.join(dir, co.baseUrl || '.');
    for (const [k, v] of Object.entries(co.paths || {})) {
      if (!Array.isArray(v) || !v.length || seenKey.has(k)) continue; seenKey.add(k);
      if (k.endsWith('/*')) alias.push({ find: new RegExp('^' + k.slice(0, -2).replace(/[.*+?^${}()|[\]\\/]/g, '\\$&') + '/(.*)$'), replacement: path.join(baseUrl, v[0].replace(/\*$/, '')) + '/$1' });
      else alias.push({ find: new RegExp('^' + k.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&') + '$'), replacement: path.join(baseUrl, v[0]) });
    }
    const ext = [].concat(tsc.extends || []).filter(x => typeof x === 'string' && x.startsWith('.'));
    for (const x of ext) addPaths(path.join(dir, x.endsWith('.json') ? x : x + '.json'), depth + 1);
    for (const r of tsc.references || []) if (r && typeof r.path === 'string') {
      const p = path.join(dir, r.path); addPaths(p.endsWith('.json') ? p : path.join(p, 'tsconfig.json'), depth + 1);
    }
  };
  addPaths(path.join(app, 'tsconfig.json'), 0); addPaths(path.join(app, 'jsconfig.json'), 0);
  if (h.providers) fs.writeFileSync(path.join(dir, 'providers.jsx'), h.providers);
  const cls = (h.html_class || '').replace(/[^A-Za-z0-9 _-]/g, '');
  for (const t of job.targets) {
    if (t.method !== 'harness') continue;
    const comp = path.join(t.component_root === 'repo' ? root : app, t.component);
    const props = t.props_js ? t.props_js : 'export default ' + JSON.stringify(t.props || {}) + ';';
    fs.writeFileSync(path.join(dir, `props-${t.id}.jsx`), props);
    const css = (h.css || []).map(c => `import ${JSON.stringify(path.join(app, c))};`).join('\n');
    const wrapOpen = h.providers ? 'React.createElement(Providers,null,' : '(', wrapClose = ')';
    fs.writeFileSync(path.join(dir, `main-${t.id}.jsx`), `import React from 'react';\nimport {createRoot} from 'react-dom/client';\n${css}\n` +
      (h.providers ? `import Providers from './providers.jsx';\n` : '') +
      `import * as M from ${JSON.stringify(comp)};\nimport props from './props-${t.id}.jsx';\n` +
      `const C = M[${JSON.stringify(t.export || 'default')}] || M.default;\n` +
      `createRoot(document.getElementById('root')).render(${wrapOpen}React.createElement(C, props)${wrapClose});\n`);
    fs.writeFileSync(path.join(dir, `${t.id}.html`), `<!doctype html><html class="${cls}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>` +
      `<body><div id="root"></div><script type="module" src="./main-${t.id}.jsx"></script></body></html>`);
  }
  process.chdir(app);       // PostCSS and Tailwind v3 find their config from the working directory
  const own = pkgDir('vite', [app, root]) && pkgDir('@vitejs/plugin-react', [app, root]);
  const bases = own ? [app, root] : ['/opt/codecop'];
  const vite = await importPkg('vite', bases), react = await importPkg('@vitejs/plugin-react', bases);
  // the providers module (and props modules) sit in .codecop-harness/: a relative import that does not resolve there is
  // read from the app's directory, the folder the profile's paths are relative to
  const fromApp = { name: 'codecop-harness-relative', enforce: 'pre', async resolveId(src, importer, o) {
    if (!importer || !src.startsWith('.') || path.dirname(importer.split('?')[0]) !== dir) return null;
    const here = await this.resolve(src, importer, { ...o, skipSelf: true });
    if (here) return here;
    return this.resolve(path.join(app, src), importer, { ...o, skipSelf: true });
  } };
  const plugins = [fromApp, react()];
  const pj = readJson(path.join(app, 'package.json')) || {};
  const deps = { ...(pj.dependencies || {}), ...(pj.devDependencies || {}) };
  if (deps['@tailwindcss/vite']) { const tw = await importPkg('@tailwindcss/vite', [app, root]); if (tw) plugins.push(tw()); }
  else if (deps.tailwindcss && !postcssConfig(app, pj)) {      // Tailwind 4 built by another tool (a Next plugin)
    const tw = await tailwind4(app, root); if (tw) plugins.push(tw);
  }
  const env = { NODE_ENV: 'development', ...(h.env || {}) };
  // import.meta.env too: Vite reads VITE_* (its envPrefix) from process.env when no env file names them
  for (const [k, v] of Object.entries(h.env || {})) if (/^[A-Z_][A-Z0-9_]*$/.test(k)) process.env[k] = String(v);
  const logger = vite.createLogger('warn');      // Vite's errors (a module that does not transform) into the log the agent reads
  for (const lvl of ['error', 'warn']) { const f = logger[lvl].bind(logger); logger[lvl] = (m, o) => { serverLog = (serverLog + String(m) + '\n').slice(-20000); f(m, o); }; }
  // the app's own compile-time constants (`define` in its vite config, such as a version string): a component that reads
  // one throws "X is not defined" in a harness without them. The config runs here, inside the render container.
  let appDefine = {};
  try {
    const cf = ['vite.config.ts', 'vite.config.mts', 'vite.config.js', 'vite.config.mjs'].map(f => path.join(app, f)).find(f => fs.existsSync(f));
    if (cf && typeof vite.loadConfigFromFile === 'function') {
      const got = await vite.loadConfigFromFile({ command: 'serve', mode: 'development' }, cf, app, 'silent');
      const d = got && got.config && got.config.define;
      if (d && typeof d === 'object') appDefine = d;
    }
  } catch (e) { log('harness: the app vite config was not read for its define:', String(e && e.message || e).slice(0, 200)); }
  server = await vite.createServer({
    root: app, configFile: false, cacheDir: '/tmp/vc', logLevel: 'warn', customLogger: logger, clearScreen: false, plugins,
    resolve: { alias, dedupe: ['react', 'react-dom'] },
    define: { ...appDefine, 'process.env': JSON.stringify(env), global: 'globalThis' },
    server: { host: '127.0.0.1', port: 5173, strictPort: true, hmr: false, watch: null, fs: { strict: false } },
    optimizeDeps: { entries: job.targets.filter(t => t.method === 'harness').map(t => `.codecop-harness/${t.id}.html`) },
  });
  await server.listen();
  log('harness: vite from', own ? 'the repository' : 'the image', 'aliases', alias.length);
  return 'http://127.0.0.1:5173';
}

// ---- the app's own dev server ----------------------------------------------------------------------------------------
let serverLog = '';
async function startDev(d) {
  const app = job.app, root = job.root, port = Number(d.port || 3000);
  const bin = String(d.bin || 'next').replace(/[^A-Za-z0-9._-]/g, '');
  const exe = [app, root].map(b => path.join(b, 'node_modules', '.bin', bin)).find(f => fs.existsSync(f));
  if (!exe) throw Object.assign(new Error(`node_modules/.bin/${bin} not found`), { reason: 'render_setup_failed' });
  const args = (d.args || (bin === 'next' ? ['dev', '-p', String(port)] : ['--port', String(port), '--host', '127.0.0.1', '--strictPort'])).map(String);
  const env = { ...process.env, ...(d.env || {}), NODE_OPTIONS: `--max-old-space-size=${S.dev_heap_mb}`, NEXT_TELEMETRY_DISABLED: '1',
    PORT: String(port), BROWSER: 'none', CI: '1', HOME: '/tmp', NODE_ENV: 'development' };
  server = cp.spawn(exe, args, { cwd: app, env, stdio: ['ignore', 'pipe', 'pipe'] });
  server.stdout.on('data', b => { serverLog = (serverLog + b).slice(-20000); });
  server.stderr.on('data', b => { serverLog = (serverLog + b).slice(-20000); });
  server.on('exit', c => log('dev server exited', c));
  log('dev:', bin, args.join(' '));
  return `http://localhost:${port}`;
}

// the server's own error lines (a module Vite cannot transform, a dev server compile error), for the profile's repair
const serverErrors = () => { const l = serverLog.split('\n').filter(x => /error/i.test(x) && !/^\s+at /.test(x)); return l.length ? '\nserver: ' + [...new Set(l)].slice(-4).join('\n').slice(0, 1200) : ''; };

async function ready(base, readyPath) {
  const until = Date.now() + S.ready_timeout_s * 1000;
  while (Date.now() < until) {
    try { const r = await fetch(base + (readyPath || '/'), { signal: AbortSignal.timeout(15000) }); if (r.status) return true; } catch (e) { }
    if (server && server.exitCode !== null && server.exitCode !== undefined) return false;
    await sleep(1000);
  }
  return false;
}

// ---- in-page checks ----------------------------------------------------------------------------------------------------
// Runs in the page: finds the interactive elements, marks them, measures overflow, cover, handlers, focus.
function pageChecks(opts) {
  const SEL = 'button,a,input,select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=menuitemcheckbox],' +
    '[role=menuitemradio],[role=checkbox],[role=switch],[role=option],[role=combobox],[role=radio],[role=slider],[onclick],[tabindex]';
  const set = new Set(document.querySelectorAll(SEL));
  let n = 0;
  for (const el of document.body.querySelectorAll('*')) {
    if (++n > 8000) break;
    if (set.has(el)) continue;
    const cs = getComputedStyle(el);
    if (cs.cursor === 'pointer' && el.parentElement && getComputedStyle(el.parentElement).cursor !== 'pointer') set.add(el);
  }
  const hidden = el => !!el.closest('[aria-hidden=true],[inert]') || (el.tagName === 'INPUT' && el.type === 'hidden');
  const all = [...set].filter(el => !hidden(el) && !el.closest('#__codecop_overlay'));
  // drop an element inside another one we keep that is a button or link (an icon in a button)
  const kept = all.filter(el => { const p = el.parentElement && el.parentElement.closest('button,a[href],[role=button],[role=link],[role=tab],[role=menuitem]'); return !p || !set.has(p); });
  const desc = el => { if (!el) return ''; const id = el.id ? '#' + el.id : ''; const c = (typeof el.className === 'string' ? el.className : '').trim().split(/\s+/).slice(0, 3).filter(Boolean).map(x => '.' + x).join('');
    return el.tagName.toLowerCase() + id + c + (el.textContent ? ' "' + el.textContent.trim().replace(/\s+/g, ' ').slice(0, 40) + '"' : ''); };
  const box = r => ({ x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) });
  // some of the element's own text lies past its left or right edge (scrollWidth also counts positioned or transformed
  // layers such as a map's tile panes or a carousel track, which are clipped on purpose and hold no text)
  const textPastBox = (el, r) => {
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    for (let n = w.nextNode(), k = 0; n && k < 400; n = w.nextNode(), k++) {
      if (!n.nodeValue.trim()) continue;
      range.selectNodeContents(n);
      for (const tr of range.getClientRects()) if (tr.width > 0 && (tr.right > r.right + 1 || tr.left < r.left - 1)) return true;
    }
    return false;
  };
  const roleOf = el => el.getAttribute('role') || ({ A: el.hasAttribute('href') ? 'link' : '', BUTTON: 'button', SELECT: 'combobox', TEXTAREA: 'textbox', SUMMARY: 'button' }[el.tagName] ??
    (el.tagName === 'INPUT' ? (['checkbox', 'radio', 'range'].includes(el.type) ? el.type : ['button', 'submit', 'reset'].includes(el.type) ? 'button' : 'textbox') : ''));
  const quickName = el => (el.getAttribute('aria-label') || el.getAttribute('title') || (el.innerText || '').trim() || el.getAttribute('placeholder') || el.getAttribute('name') || el.value || '').replace(/\s+/g, ' ').slice(0, 60);
  const FW = /^on(Click|MouseDown|MouseUp|PointerDown|PointerUp|KeyDown|KeyUp|TouchStart|TouchEnd|Select|Change|Submit)(Capture)?$/;
  const fwHandlers = el => {
    const out = [];
    for (const k of Object.keys(el)) {
      if (k.startsWith('__reactProps$')) { const p = el[k] || {}; for (const [n, v] of Object.entries(p)) if (FW.test(n) && typeof v === 'function') out.push('react:' + n); }
      else if (k === '_vei') { for (const [n, v] of Object.entries(el._vei || {})) if (v) out.push('vue:' + n); }
      else if (/^__(click|pointerdown|mousedown|keydown)$/.test(k) && el[k]) out.push('svelte:' + k.slice(2));
    }
    if (el.__vnode && el.__vnode.props) for (const n of Object.keys(el.__vnode.props)) if (FW.test(n)) out.push('vue:' + n);
    for (const n of ['onclick', 'onmousedown', 'onpointerdown', 'onkeydown']) if (typeof el[n] === 'function') out.push('dom:' + n);
    return [...new Set(out)];
  };
  // the React components that render an element, innermost first (function or class names, display names): the inventory
  // names an element by its component and the one it sits in, which is how a control with no text is found on the page
  const fname = ty => !ty || typeof ty === 'string' ? '' : ty.displayName || ty.name || (ty.render && (ty.render.displayName || ty.render.name)) || (ty.type && fname(ty.type)) || '';
  const owners = el => {
    const k = Object.keys(el).find(x => x.startsWith('__reactFiber$'));
    const out = [];
    for (let f = k ? el[k] : null, n = 0; f && n < 400 && out.length < 24; f = f.return, n++) {
      const nm = fname(f.type);
      if (nm && /^[A-Z]/.test(nm) && out[out.length - 1] !== nm) out.push(nm.slice(0, 60));
    }
    return out;
  };
  const isRoot = el => Object.keys(el).some(k => k.startsWith('__reactContainer$')) || el === document.body || el === document.documentElement;
  const NATIVE_FOCUS = el => (['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'SUMMARY', 'IFRAME'].includes(el.tagName)) || (el.tagName === 'A' && el.hasAttribute('href')) || el.isContentEditable;
  const vw = document.documentElement.clientWidth, vh = innerHeight;
  window.__cc = { els: kept };
  const out = [];
  const seen = {};
  kept.slice(0, opts.max).forEach((el, i) => {
    el.setAttribute('data-cc-i', String(i));
    const cs = getComputedStyle(el), r = el.getBoundingClientRect(), tag = el.tagName.toLowerCase(), role = roleOf(el), name = quickName(el);
    const k0 = tag + '|' + role + '|' + name; seen[k0] = (seen[k0] || 0) + 1;
    const rec = { i, key: k0 + '|' + seen[k0], tag, role, text: name, box: box(r), problems: [], handlers: [], native_needed: false, info: {}, owners: owners(el) };
    const visible = r.width * r.height >= 4 && r.width > 1 && r.height > 1 && cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity) > 0.01;
    rec.visible = visible;
    out.push(rec);
    if (!visible) return;
    const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
    rec.disabled = !!disabled;
    // overflow: its own text wider than its box, or its box outside an ancestor's box (not inside a scroll container,
    // not with an ellipsis, not when it or an ancestor between is positioned out of the flow)
    if (!['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName) && el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 1 &&
        !['auto', 'scroll'].includes(cs.overflowX) && cs.textOverflow !== 'ellipsis' && (el.innerText || '').trim() && textPastBox(el, r)) {
      rec.problems.push({ check: 'overflow', how: cs.overflowX === 'visible' ? 'content_spills' : 'content_cut', scroll_width: el.scrollWidth, client_width: el.clientWidth, box: box(r) });
    } else {
      let child = el, a = el.parentElement, found = null;
      while (a && a !== document.body && a !== document.documentElement && !found) {
        const ccs = getComputedStyle(child);
        if (ccs.position === 'absolute' || ccs.position === 'fixed') break;
        const acs = getComputedStyle(a);
        if (['auto', 'scroll'].includes(acs.overflowX)) break;
        const ar = a.getBoundingClientRect();
        if (ar.width > 0 && (r.right > ar.right + 1.5 || r.left < ar.left - 1.5))
          found = { check: 'overflow', how: acs.overflowX === 'visible' ? 'spills_out_of' : 'cut_by', ancestor: desc(a), box: box(r), ancestor_box: box(ar), by_px: Math.round(Math.max(r.right - ar.right, ar.left - r.left)) };
        child = a; a = a.parentElement;
      }
      if (!found && cs.position !== 'fixed') {
        let p = el.parentElement, scrolls = false;
        while (p && p !== document.documentElement) { if (['auto', 'scroll'].includes(getComputedStyle(p).overflowX)) { scrolls = true; break; } p = p.parentElement; }
        if (!scrolls && (r.right + scrollX > vw + 1.5 || r.left + scrollX < -1.5)) found = { check: 'overflow', how: 'outside_viewport', box: box(r), viewport_width: vw };
      }
      if (found) rec.problems.push(found);
    }
    // handlers
    const anc = [];
    for (let p = el, lvl = 0; p && lvl <= 3 && !isRoot(p); p = p.parentElement, lvl++) {
      for (const h of fwHandlers(p)) anc.push(lvl ? `${h}@${lvl}` : h);
    }
    rec.handlers = anc;
    const link = el.closest('a[href]'), href = link && link.getAttribute('href');
    const navigates = !!(href && href !== '#' && !/^javascript:/i.test(href));
    const submits = (el.tagName === 'BUTTON' || el.tagName === 'INPUT') && ['submit', 'reset'].includes(el.type) && !!el.form;
    const nativeBehaviour = ['INPUT', 'SELECT', 'TEXTAREA', 'SUMMARY', 'LABEL', 'OPTION'].includes(el.tagName) || !!el.closest('label');
    const clickable = !nativeBehaviour && (['BUTTON', 'A'].includes(el.tagName) || ['button', 'link', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option', 'checkbox', 'switch', 'radio'].includes(role)
      || cs.cursor === 'pointer' || el.hasAttribute('onclick'));
    rec.clickable = clickable; rec.handled = navigates || submits || anc.length > 0;
    rec.native_needed = clickable && !disabled && !rec.handled;   // the driver asks the browser for native listeners
    // focus
    if (clickable && !disabled && !NATIVE_FOCUS(el) && !el.hasAttribute('tabindex'))
      rec.problems.push({ check: 'not_focusable', how: 'no_tabindex', tag });
    rec.focusable = NATIVE_FOCUS(el) || el.hasAttribute('tabindex');
  });
  // covered: the element at its centre (scrolled into view first)
  const sx = scrollX, sy = scrollY;
  for (const rec of out) {
    if (!rec.visible) continue;
    const el = kept[rec.i];
    let r = el.getBoundingClientRect();
    if (r.top < 0 || r.left < 0 || r.bottom > vh || r.right > vw) { el.scrollIntoView({ block: 'center', inline: 'center' }); r = el.getBoundingClientRect(); }
    let cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    if (cx < 0 || cy < 0 || cx >= vw || cy >= vh) continue;
    let top = document.elementFromPoint(cx, cy);
    if (top && top !== el && !el.contains(top) && !top.contains(el)) {
      // under a sticky header or footer of a scrolling region (a dialog's body): what a person sees after scrolling it to
      // the middle is what counts
      el.scrollIntoView({ block: 'center', inline: 'nearest' }); r = el.getBoundingClientRect();
      cx = r.left + r.width / 2; cy = r.top + r.height / 2;
      if (cx < 0 || cy < 0 || cx >= vw || cy >= vh) continue;
      top = document.elementFromPoint(cx, cy);
    }
    rec.covered_checked = true;
    if (top && top !== el && !el.contains(top) && !top.contains(el)) {
      const cover = top.closest('[data-cc-i]') || top;
      // whether the cover is a fixed or sticky layer (it, or an ancestor): such a layer is what a change to it is about
      let fl = top, floats = false;
      while (fl && fl.nodeType === 1) { const pos = getComputedStyle(fl).position; if (pos === 'fixed' || pos === 'sticky') { floats = true; break; } fl = fl.parentElement; }
      rec.problems.push({ check: 'covered', top: desc(top), top_floats: floats, cover_box: box(cover.getBoundingClientRect()), box: box(r), point: { x: Math.round(cx), y: Math.round(cy) } });
      top.setAttribute('data-cc-cover', String(rec.i));
    }
  }
  scrollTo(sx, sy);
  return out;
}

// Runs in the page: the names of the React components mounted on it (a component with no control of its own, such as a
// chart or a cell, is on the page when its name is), with how many times each is mounted.
function componentsOnPage() {
  const fname = ty => !ty || typeof ty === 'string' ? '' : ty.displayName || ty.name || (ty.render && (ty.render.displayName || ty.render.name)) || (ty.type && fname(ty.type)) || '';
  const out = {};
  const roots = [];
  for (const el of document.querySelectorAll('body, body *')) {
    const k = Object.keys(el).find(x => x.startsWith('__reactContainer$'));
    if (k && el[k]) roots.push(el[k]);
    if (roots.length > 8) break;
  }
  let n = 0;
  const stack = roots.map(r => r.stateNode && r.stateNode.current || r);
  while (stack.length && n < 50000) {
    const f = stack.pop(); n++;
    const nm = fname(f.type);
    if (nm && /^[A-Z]/.test(nm)) out[nm.slice(0, 60)] = (out[nm.slice(0, 60)] || 0) + 1;
    if (f.sibling) stack.push(f.sibling);
    if (f.child) stack.push(f.child);
  }
  return out;
}

// ---- per page and variant ------------------------------------------------------------------------------------------
// transport errors are the sandbox's own doing (no network; mocked answers of the wrong type for a stream or socket; a
// request to the app's API host, which is another origin than the harness's): never a console error of the page's code
const NETFAIL = /Failed to load resource|net::ERR_|ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|ERR_INTERNET_DISCONNECTED|ERR_BLOCKED_BY_CLIENT|EventSource|WebSocket connection|Failed to fetch|NetworkError when attempting to fetch|MIME type \("[^"]*"\) is not|has been blocked by CORS policy|Cross-Origin Request Blocked/;
// React's duplicate-key warning names the key; when every part of it is a value the sandbox supplied (a mock's answer,
// the harness props), the duplicates are the sandbox's data (one mock answers every page of a list the same), not the code's
function sandboxKey(text, data) {
  if (!/Encountered two children with the same key/.test(text)) return false;
  const b = text.match(/same key, `([^`]*)`/);
  let key = b && b[1] !== '%s' ? b[1] : null;
  if (!key) { const a = text.match(/%s\s+([^\n]+?)\s*(?:\n|$)/); key = a && a[1]; }
  if (!key) return false;
  const parts = key.split(/[:|,/]/).map(x => x.trim()).filter(x => x.length >= 2);
  return parts.length > 0 && parts.some(x => x.length >= 4) && parts.every(x => data.includes(x));
}
function sandboxData(t) {
  const mocks = [...(t.mocks || []), ...(job.mocks || [])].map(m => m.body !== undefined ? String(m.body) : JSON.stringify(m.json === undefined ? {} : m.json));
  return [...mocks, JSON.stringify(t.props || {}), String(t.props_js || '')].join('\n');
}
let shotN = 0, probeN = 0;
function writeProbe(obj) { const f = `probes/${++probeN}.json`; fs.writeFileSync(tdir(f), JSON.stringify(obj, null, 1)); return f; }

async function applyMocks(ctx, mocks, unmatched, base) {
  const origin = new URL(base).origin;
  const json = (m) => ({ status: Number(m.status || 200), contentType: m.content_type || 'application/json',
    headers: { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-credentials': 'true', ...(m.headers || {}) },
    body: m.body !== undefined ? String(m.body) : JSON.stringify(m.json === undefined ? {} : m.json) });
  await ctx.route('**/*', async route => {
    const req = route.request(), u = req.url();
    if (req.method() === 'OPTIONS' && !u.startsWith(origin)) return route.fulfill({ status: 204, headers: { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*' } });
    for (const m of mocks) {
      if (m.method && m.method.toUpperCase() !== req.method()) continue;
      const hit = m.regex ? new RegExp(m.regex).test(u) : (m.url && (u === m.url || globMatch(m.url, u)));
      if (hit) return route.fulfill(json(m));
    }
    if (u.startsWith(origin) && ['fetch', 'xhr', 'eventsource'].includes(req.resourceType()) && !/[?&](import|v=|t=)|\/@|\/node_modules\//.test(u))
      unmatched.push(req.method() + ' ' + u.replace(origin, '').slice(0, 200) + ' (same origin, no mock)');     // data the page asked its own origin for
    if (u.startsWith(origin) || u.startsWith('data:') || u.startsWith('blob:')) return route.continue();
    unmatched.push(req.method() + ' ' + u.slice(0, 200));
    return route.abort('blockedbyclient');
  });
}
function globMatch(g, u) {
  const re = new RegExp('^' + g.split('**').map(p => p.split('*').map(x => x.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('[^/]*')).join('.*') + '$');
  return re.test(u);
}

async function newContext(t, width, theme, base) {
  const ctx = await browser.newContext({ viewport: { width, height: Number(t.height || 900) }, colorScheme: theme === 'dark' ? 'dark' : 'light', serviceWorkers: 'block' });
  const unmatched = [];
  await applyMocks(ctx, [...(t.mocks || []), ...(job.mocks || [])], unmatched, base);
  const cookies = [...(job.cookies || []), ...(t.cookies || [])].map(c => ({ ...c, url: c.url || base }));
  if (cookies.length) await ctx.addCookies(cookies);
  const ls = { ...(job.local_storage || {}), ...(t.local_storage || {}) };
  const mode = job.theme_mode || 'media';
  await ctx.addInitScript(([ls, theme, mode, attr]) => {
    try { for (const [k, v] of Object.entries(ls)) localStorage.setItem(k, v); if (mode !== 'media') localStorage.setItem('theme', theme); } catch (e) { }
    const set = () => { const h = document.documentElement; if (!h) return; if (mode === 'class') { h.classList.toggle('dark', theme === 'dark'); h.classList.toggle('light', theme !== 'dark'); } else if (mode === 'attr') h.setAttribute(attr || 'data-theme', theme); };
    set(); document.addEventListener('DOMContentLoaded', set);
  }, [ls, theme, mode, job.theme_attr || 'data-theme']);
  ctx.on('page', async p => { try { if (await p.opener()) await p.close(); } catch (e) { } });     // a popup a click opened
  return { ctx, unmatched };
}

// the theme the page shows (light or dark), measured: an app may keep its own theme whatever the requested one, and a file
// name must say what the image shows. The first opaque background behind the viewport's centre and corners decides.
function seenTheme() {
  const lum = el => {
    for (; el; el = el.parentElement) {
      const m = (getComputedStyle(el).backgroundColor || '').match(/[\d.]+/g);
      if (m && m.length >= 3 && (m.length < 4 || Number(m[3]) > 0.5)) return (0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]) / 255;
    }
    // no background anywhere: the browser's canvas, dark when the page asks for a dark color scheme only
    const cs = getComputedStyle(document.documentElement).colorScheme || '';
    return /dark/.test(cs) && !/light/.test(cs) ? 0 : 1;
  };
  const W = innerWidth, H = innerHeight, pts = [[W / 2, H / 2], [8, 8], [W - 8, 8], [8, H - 8], [W - 8, H - 8]];
  const dark = pts.filter(([x, y]) => lum(document.elementFromPoint(x, y)) < 0.4).length;
  return dark * 2 > pts.length ? 'dark' : 'light';
}

// the target's steps (a tab, a dialog trigger, a row to expand): each clicked once, in order; a step that fails is noted
// and the rest still run (the page as it is is still checked)
async function runSteps(page, t) {
  const out = [];
  for (const st of (Array.isArray(t.steps) ? t.steps : []).slice(0, 8)) {
    try {
      let loc = null;
      if (st.click) loc = page.locator(st.click).first();
      else if (st.click_text && st.role) loc = page.getByRole(st.role, { name: st.click_text }).first();
      else if (st.click_text) loc = page.getByText(st.click_text, { exact: false }).first();
      if (loc) await loc.click({ timeout: 5000 });
      if (st.wait_for) await page.waitForSelector(st.wait_for, { state: 'attached', timeout: 10000 });
      await page.waitForTimeout(400);
      out.push({ step: st, ok: true });
    } catch (e) { out.push({ step: st, ok: false, error: String(e.message || e).slice(0, 200) }); log('step', JSON.stringify(st).slice(0, 120), String(e.message || e).slice(0, 160)); }
  }
  return out;
}

async function load(page, url, t, opts = {}) {
  let last = '';
  // a dev server compiles a route on its first load (tried again); a harness page is ready at once or broken
  const harness = t.method === 'harness', wait = (harness ? S.harness_wait_s : S.goto_timeout_s) * 1000;
  for (let i = 0; i < (harness ? 1 : 3); i++) {
    try {
      const r = await page.goto(url, { waitUntil: 'load', timeout: wait });
      if (t.wait_for) await page.waitForSelector(t.wait_for, { state: 'attached', timeout: wait });
      await page.waitForTimeout(S.settle_ms);
      const steps = opts.steps === false ? [] : await runSteps(page, t);
      return { ok: true, status: r ? r.status() : 0, steps };
    } catch (e) { last = String(e.message || e).slice(0, 600); log('load retry', i, last.slice(0, 200)); await sleep(2000); }
  }
  let body = '';
  try { body = (await page.evaluate(() => document.body ? document.body.innerText : '')).slice(0, 400); } catch (e) { }
  return { ok: false, error: last, body };
}

async function nativeListeners(cdp, i) {
  const out = [];
  for (let lvl = 0; lvl <= 3; lvl++) {
    const expr = `(()=>{let e=window.__cc.els[${i}];for(let k=0;k<${lvl}&&e;k++)e=e.parentElement;if(!e||e===document.body||Object.keys(e).some(k=>k.startsWith('__reactContainer$')))return null;return e})()`;
    const r = await cdp.send('Runtime.evaluate', { expression: expr });
    if (!r.result || !r.result.objectId) break;
    const l = await cdp.send('DOMDebugger.getEventListeners', { objectId: r.result.objectId, depth: 0 });
    for (const x of l.listeners || []) if (/^(click|mousedown|mouseup|pointerdown|pointerup|keydown|touchstart|touchend)$/.test(x.type)) out.push(lvl ? `native:${x.type}@${lvl}` : `native:${x.type}`);
    await cdp.send('Runtime.releaseObject', { objectId: r.result.objectId }).catch(() => { });
  }
  return out;
}
async function axName(cdp, i) {
  const r = await cdp.send('Runtime.evaluate', { expression: `window.__cc.els[${i}]` });
  if (!r.result || !r.result.objectId) return null;
  try {
    const ax = await cdp.send('Accessibility.getPartialAXTree', { objectId: r.result.objectId, fetchRelatives: false });
    const n = (ax.nodes || [])[0];
    return n ? String((n.name && n.name.value) || '').trim() : null;
  } finally { await cdp.send('Runtime.releaseObject', { objectId: r.result.objectId }).catch(() => { }); }
}

async function shotOf(page, rec, prob) {
  if (shotN >= S.max_shots) return '';
  const rect = await page.evaluate(([i, check]) => {
    const el = window.__cc.els[i]; if (!el) return null;
    el.scrollIntoView({ block: 'center', inline: 'nearest' });
    const rs = [el.getBoundingClientRect()];
    el.style.setProperty('outline', '3px solid #e5007a', 'important'); el.style.setProperty('outline-offset', '1px', 'important');
    if (check === 'covered') { const c = document.querySelector(`[data-cc-cover="${i}"]`); if (c) { rs.push(c.getBoundingClientRect()); c.style.setProperty('outline', '3px dashed #ff8a00', 'important'); } }
    if (check === 'overflow' && el.parentElement) { let a = el.parentElement; for (let k = 0; k < 6 && a; k++, a = a.parentElement) { const r = a.getBoundingClientRect(); if (r.width < innerWidth * 0.95) { rs.push(r); a.style.setProperty('outline', '2px dashed #1f6feb', 'important'); break; } } }
    const x0 = Math.min(...rs.map(r => r.left)), y0 = Math.min(...rs.map(r => r.top)), x1 = Math.max(...rs.map(r => r.right)), y1 = Math.max(...rs.map(r => r.bottom));
    return { x: x0, y: y0, w: x1 - x0, h: y1 - y0, vw: document.documentElement.clientWidth, vh: innerHeight };
  }, [rec.i, prob.check]);
  if (!rect) return '';
  const pad = 40, x = Math.max(0, rect.x - pad), y = Math.max(0, rect.y - pad);
  const w = Math.min(rect.vw - x, rect.w + 2 * pad), h = Math.min(rect.vh - y, rect.h + 2 * pad);
  const f = `shots/${++shotN}.png`;
  try { if (w > 4 && h > 4) await page.screenshot({ path: tdir(f), clip: { x, y, width: w, height: h } }); else await page.screenshot({ path: tdir(f) }); }
  catch (e) { log('shot', String(e.message).slice(0, 200)); return ''; }
  await page.evaluate(() => { for (const e of document.querySelectorAll('[data-cc-i],[data-cc-cover]')) { e.style.removeProperty('outline'); e.style.removeProperty('outline-offset'); }
    for (const e of document.querySelectorAll('*')) if (e.style && e.style.outline && /dashed/.test(e.style.outline)) { e.style.removeProperty('outline'); } });
  return f;
}

function probeApi(page, ctx, cdp, out) {
  const q = sel => page.locator(sel).first();
  return {
    requests(pattern) {          // every request whose URL contains the pattern (or matches the RegExp): method, url, body
      const got = [];
      page.on('request', r => { const u = r.url(); if (pattern instanceof RegExp ? pattern.test(u) : u.includes(pattern)) got.push({ method: r.method(), url: u, body: r.postData() }); });
      return got;
    },
    async elementAt(sel) {       // the element at the centre of sel: itself, or what covers it
      return page.evaluate(s => { const el = document.querySelector(s); if (!el) return null; el.scrollIntoView({ block: 'center' }); const r = el.getBoundingClientRect();
        const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return { self: !!t && (t === el || el.contains(t)), top: t ? t.outerHTML.slice(0, 200) : null, box: [r.left, r.top, r.width, r.height] }; }, sel);
    },
    async handlers(sel) {        // framework and native listeners on sel and three ancestors
      const i = await page.evaluate(s => { const el = document.querySelector(s); if (!el) return -1; window.__cc = window.__cc || { els: [] }; window.__cc.els.push(el); return window.__cc.els.length - 1; }, sel);
      if (i < 0) return null;
      const fw = await page.evaluate(i => { const el = window.__cc.els[i]; const o = []; for (let p = el, l = 0; p && l <= 3; p = p.parentElement, l++) for (const k of Object.keys(p)) if (k.startsWith('__reactProps$')) for (const [n, v] of Object.entries(p[k] || {})) if (/^on[A-Z]/.test(n) && typeof v === 'function') o.push(n + (l ? '@' + l : '')); return o; }, i);
      return { framework: fw, native: await nativeListeners(cdp, i) };
    },
    async domDiff(sel, action) { // the subtree's text and markup before and after action()
      const snap = () => page.evaluate(s => { const e = document.querySelector(s); return e ? { text: e.innerText, html: e.outerHTML.slice(0, 20000) } : null; }, sel);
      const before = await snap(); await action(); await page.waitForTimeout(300); const after = await snap();
      return { before, after, changed: JSON.stringify(before) !== JSON.stringify(after) };
    },
    async timed(sel, action, ms) { // sel's text and attributes at each time after action() starts
      const states = []; const t = Date.now(); const p = action();
      for (const m of ms || [0, 100, 300, 1000]) { const wait = m - (Date.now() - t); if (wait > 0) await page.waitForTimeout(wait);
        states.push({ ms: Date.now() - t, state: await page.evaluate(s => { const e = document.querySelector(s); return e ? { text: e.innerText.slice(0, 500), attrs: Object.fromEntries([...e.attributes].map(a => [a.name, a.value])) } : null; }, sel) }); }
      await p; return states;
    },
    async shot(sel) { const f = `shots/${++shotN}.png`; if (sel) await q(sel).screenshot({ path: tdir(f) }); else await page.screenshot({ path: tdir(f) }); out.shots.push(f); return f; },
    set(obj) { out.result = { ...(out.result || {}), ...obj }; },
  };
}

async function runTarget(t, base) {
  const tr = { id: t.id, method: t.method, url: '', variants: [], elements: {}, page_errors: [], probes: [], state: 'rendered', reason: '', detail: '' };
  result.targets.push(tr);
  T = String(t.id).replace(/[^A-Za-z0-9_-]/g, '_'); shotN = 0; probeN = 0;
  fs.mkdirSync(tdir('shots'), { recursive: true }); fs.mkdirSync(tdir('probes'), { recursive: true });
  const url = t.method === 'harness' ? `${base}/.codecop-harness/${t.id}.html` : base + (t.path || '/');
  tr.url = url.replace(base, '');
  let first = true;
  const data = sandboxData(t), noise = x => NETFAIL.test(x) || sandboxKey(x, data);
  variants: for (const width of job.widths) for (const theme of job.themes) {
    if (finished) return;
    const v = { width, theme, loaded: false, console_errors: [], network_failures: [], page_shot: '', elements: 0 };
    tr.variants.push(v);
    const { ctx, unmatched } = await newContext(t, width, theme, base);
    const page = await ctx.newPage();
    page.on('dialog', d => d.dismiss().catch(() => { }));
    const errs = [];
    page.on('console', m => { if (m.type() === 'error') errs.push({ text: m.text().slice(0, 500), at: Date.now() }); });
    page.on('pageerror', e => errs.push({ text: ('pageerror: ' + (e.message || e)).slice(0, 500), at: Date.now() }));
    page.on('response', async r => { if (r.status() >= 500 && r.url().startsWith(base)) { let b = ''; try { b = (await r.text()).slice(0, 600); } catch (e) { }
      errs.push({ text: `HTTP ${r.status()} ${r.url().replace(base, '')}: ${b}`, at: Date.now() }); } });
    const L = await load(page, url, t);
    if (!L.ok) {
      v.error = L.error; v.body = L.body;
      const um = [...new Set(unmatched)].slice(0, 30);     // a page that did not load often waited on data no mock answered
      v.unmatched_requests = um;
      if (first) { tr.state = 'not_rendered'; tr.reason = 'page_failed'; tr.detail = L.error + (L.body ? '\nbody: ' + L.body : '') +
        (errs.length ? '\nconsole errors: ' + errs.slice(0, 6).map(e => e.text.slice(0, 300)).join('\n') : '') +
        (um.length ? '\nrequests no mock answered: ' + um.slice(0, 10).join('; ') : '') + serverErrors(); }
      await ctx.close();
      if (first) break variants;      // the page that did not load at the first width and theme: the others would wait as long
      continue;
    }
    v.loaded = true; v.status = L.status; if (L.steps && L.steps.length) v.steps = L.steps;
    v.theme_seen = await page.evaluate(seenTheme).catch(() => theme);
    const pf = `page-${width}-${theme}.png`;
    await page.screenshot({ path: tdir(pf) }).then(() => { v.page_shot = pf; }).catch(() => { });
    const split = es => { for (const e of es) (noise(e.text) ? v.network_failures : v.console_errors).push(e.text); };
    split(errs.splice(0));
    v.unmatched_requests = [...new Set(unmatched)].slice(0, 30);
    const cdp = await ctx.newCDPSession(page);
    const recs = await page.evaluate(pageChecks, { max: S.max_elements });
    v.elements = recs.length;
    const comps = await page.evaluate(componentsOnPage).catch(() => ({}));
    tr.components = tr.components || {};
    for (const [k, c] of Object.entries(comps)) tr.components[k] = Math.max(tr.components[k] || 0, c);
    for (const rec of recs) {
      if (rec.native_needed) { rec.handlers = await nativeListeners(cdp, rec.i).catch(() => []); rec.handled = rec.handlers.length > 0; }
      if (rec.visible) {
        rec.name = await axName(cdp, rec.i).catch(() => null);
        // a widget role needs a name; an element kept only for its pointer cursor (a label around a radio, a main) has none
        if (rec.name === '' && rec.role && !['presentation', 'none'].includes(rec.role)) rec.problems.push({ check: 'no_name', role: rec.role, tag: rec.tag });
        if (rec.clickable && !rec.disabled && !rec.handled) rec.problems.push({ check: 'no_handler', role: rec.role, tag: rec.tag });
        if (!(rec.clickable && !rec.disabled && rec.handled)) rec.problems = rec.problems.filter(p => p.check !== 'not_focusable');
      }
      const e = tr.elements[rec.key] = tr.elements[rec.key] || { key: rec.key, tag: rec.tag, role: rec.role, text: rec.text, name: rec.name, variants: 0, visible_in: 0,
        checks: {}, problems: [], handlers: [], box: rec.box, owners: rec.owners || [] };
      e.variants++; if (rec.visible) e.visible_in++;
      if (rec.name !== undefined && rec.name !== null) e.name = rec.name;
      e.handlers = [...new Set([...e.handlers, ...rec.handlers])].slice(0, 12);
      if (!rec.visible) continue;
      (v.visible_keys ||= []).push(rec.key);
      const ran = ['overflow', 'no_name', ...(rec.covered_checked ? ['covered'] : []), ...(rec.clickable && !rec.disabled ? ['no_handler'] : []),
        ...(rec.clickable && !rec.disabled && rec.handled ? ['not_focusable'] : [])];
      for (const c of ran) e.checks[c] = e.checks[c] === 'problem' ? 'problem' : 'ok';
      for (const p of rec.problems) {
        e.checks[p.check] = 'problem';
        if (e.problems.some(x => x.check === p.check)) continue;       // the first width and theme that shows it
        const shot = await shotOf(page, rec, p);
        const probe = writeProbe({ schema_version: 1, check: p.check, element: rec.key, width, theme, theme_seen: v.theme_seen, passed: false, result: { url: tr.url, measured: p, handlers: rec.handlers, name: rec.name, box: rec.box } });
        e.problems.push({ check: p.check, width, theme, theme_seen: v.theme_seen, how: p.how || '', detail: p, shot, probe });
      }
    }
    // console errors on click: the first width and theme, elements with a handler, reloaded after each click
    if (first && S.max_clicks > 0) {
      const todo = recs.filter(r => r.visible && r.clickable && !r.disabled && r.handled && !r.problems.some(p => p.check === 'covered') && !(r.tag === 'a' && r.role === 'link')).slice(0, S.max_clicks);
      for (const r of todo) {
        if (finished) return;
        const e = tr.elements[r.key];
        try {
          const found = await page.evaluate(k => { const els = window.__cc && window.__cc.els || []; return els.findIndex(el => el.isConnected && el.getAttribute('data-cc-key') === k); }, r.key);
          const sel = found >= 0 ? `[data-cc-key="${r.key.replace(/"/g, '\\"')}"]` : `[data-cc-i="${r.i}"]`;
          errs.splice(0);
          await page.locator(sel).first().click({ force: true, timeout: 3000, noWaitAfter: true });
          await page.waitForTimeout(S.click_wait_ms);
          const mine = errs.splice(0).filter(x => !noise(x.text)).map(x => x.text);
          e.checks.console_error = e.checks.console_error === 'problem' ? 'problem' : 'ok';
          if (mine.length && !e.problems.some(x => x.check === 'console_error')) {
            const f = `shots/${++shotN}.png`; await page.screenshot({ path: tdir(f) }).catch(() => { });
            const probe = writeProbe({ schema_version: 1, check: 'console_error', element: r.key, width, theme, theme_seen: v.theme_seen, passed: false, result: { url: tr.url, on: 'click', errors: mine.slice(0, 10) } });
            e.checks.console_error = 'problem';
            e.problems.push({ check: 'console_error', width, theme, theme_seen: v.theme_seen, how: 'on_click', detail: { errors: mine.slice(0, 5) }, shot: f, probe });
          }
        } catch (err) { log('click', r.key, String(err.message).slice(0, 160)); }
        // back to the state the checks saw: reload, mark again
        const again = await load(page, url, t);
        if (!again.ok) break;
        errs.splice(0);
        await page.evaluate(pageChecks, { max: S.max_elements }).then(rs => page.evaluate(keys => { keys.forEach(([i, k]) => { const el = window.__cc.els[i]; if (el) el.setAttribute('data-cc-key', k); }); }, rs.map(x => [x.i, x.key]))).catch(() => { });
      }
    }
    // the agent's probe scripts for this target, at their width and theme (default: the first)
    for (const pr of (job.probes || []).filter(p => p.target === t.id && (p.width || job.widths[0]) === width && (p.theme || job.themes[0]) === theme)) {
      const o = { id: pr.id, ok: false, error: '', result: null, shots: [], width, theme, theme_seen: v.theme_seen };
      try {
        const again = await load(page, url, t, { steps: false }); if (!again.ok) throw new Error('page did not load: ' + again.error);
        const fn = new (Object.getPrototypeOf(async function () { }).constructor)('page', 'probe', pr.code);
        const ret = await Promise.race([fn(page, probeApi(page, ctx, cdp, o)), sleep((pr.timeout_s || 60) * 1000).then(() => { throw new Error('probe timed out'); })]);
        if (ret !== undefined) o.result = { ...(o.result || {}), returned: ret };
        o.ok = true;
      } catch (err) { o.error = String(err && err.message || err).slice(0, 1500); }
      o.theme_seen = await page.evaluate(seenTheme).catch(() => o.theme_seen);     // as the probe left the page
      if (!o.shots.length) {     // a probe that took no screenshot: the page as the probe left it
        const f = `shots/${++shotN}.png`;
        await page.screenshot({ path: tdir(f) }).then(() => o.shots.push(f)).catch(() => { });
      }
      o.file = writeProbe({ schema_version: 1, check: 'probe:' + pr.id, element: pr.element || '', width, theme, theme_seen: o.theme_seen,
        passed: o.result && typeof o.result.passed === 'boolean' ? o.result.passed : null, result: { ok: o.ok, error: o.error, ...(o.result || {}), shots: o.shots } });
      tr.probes.push(o);
    }
    split(errs.splice(0));
    await ctx.close();
    first = false;
  }
  if (!tr.variants.some(v => v.loaded)) { tr.state = 'not_rendered'; tr.reason = tr.reason || 'page_failed'; }
  tr.page_errors = [...new Set(tr.variants.flatMap(v => v.console_errors))].slice(0, 20);
  if (!Object.keys(tr.elements).length && serverErrors()) tr.page_errors.push(serverErrors().trim());
}

(async () => {
  const { chromium } = require('playwright-core');
  const harness = job.targets.some(t => t.method === 'harness'), dev = job.targets.some(t => t.method === 'dev_server');
  let base = '';
  try {
    if (harness && dev) throw Object.assign(new Error('one job renders with one method'), { reason: 'render_setup_failed' });
    base = harness ? await startHarness(job.harness || {}) : await startDev(job.dev || {});
    const ok = await ready(base, harness ? `/.codecop-harness/${job.targets[0].id}.html` : (job.dev && job.dev.ready_path) || '/');
    result.timings.ready_ms = Date.now() - t0;
    if (!ok) throw Object.assign(new Error('the server did not answer within ' + S.ready_timeout_s + ' s'), { reason: 'render_setup_failed' });
    browser = await chromium.launch({ executablePath: process.env.CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--renderer-process-limit=1', '--no-first-run', '--no-default-browser-check'] });
    result.setup.ok = true;
    if (harness) {      // warm Vite's dependency optimizer on every page first: a dependency found late re-bundles React
      const ctx = await browser.newContext(); const p = await ctx.newPage();     // and a page that loaded the old copy breaks
      for (const t of job.targets) { try { await p.goto(`${base}/.codecop-harness/${t.id}.html`, { waitUntil: 'load', timeout: S.harness_wait_s * 1000 }); await p.waitForTimeout(1500); } catch (e) { } }
      await ctx.close(); result.timings.warm_ms = Date.now() - t0;
    }
  } catch (e) {
    result.setup.reason = e.reason || 'render_setup_failed';
    result.setup.detail = (String(e && e.stack || e).slice(0, 2000) + '\n' + serverLog.slice(-3000));
    return finish();
  }
  for (const t of job.targets) {
    try { await runTarget(t, base); const tr = result.targets.find(x => x.id === t.id); if (tr) tr.done = true; }
    catch (e) { const tr = result.targets.find(x => x.id === t.id) || (result.targets.push({ id: t.id }), result.targets[result.targets.length - 1]); tr.state = 'not_rendered'; tr.reason = 'page_failed'; tr.detail = String(e && e.stack || e).slice(0, 2000); tr.done = true; }
  }
  result.timings.render_ms = Date.now() - t0;
  try { await browser.close(); } catch (e) { }
  finish();
})();
