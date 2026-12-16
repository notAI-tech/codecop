/* The architecture map page: three views over data/*.js (written by `codecop arch view`). No network, no framework.
   Names table row: [type e|s|v, kind, name, repository (stores: a list), chunk, ...]; everything refers to a row by number. */
(function () {
  'use strict';
  var AM = window.AM = { d: {}, w: {} };
  AM.put = function (k, v) { AM.d[k] = v; (AM.w[k] || []).forEach(function (f) { f(v); }); delete AM.w[k]; };
  function load(k) {
    return new Promise(function (ok, bad) {
      if (AM.d[k]) return ok(AM.d[k]);
      if (AM.w[k]) return AM.w[k].push(ok);
      AM.w[k] = [ok];
      var s = document.createElement('script');
      s.src = 'data/' + k + '.js';
      s.onerror = function () { delete AM.w[k]; bad(new Error('data/' + k + '.js did not load')); };
      document.head.appendChild(s);
    });
  }
  var IX, N = [], main = document.getElementById('main');

  // ---- small helpers ---------------------------------------------------------------------------------------------------
  function add(e, c) {
    if (c == null || c === false || c === '') return;
    if (Array.isArray(c)) c.forEach(function (x) { add(e, x); });
    else e.appendChild(c.nodeType ? c : document.createTextNode(String(c)));
  }
  function h(tag, a) {
    var e = document.createElement(tag), k, i;
    for (k in a || {}) {
      if (a[k] == null || a[k] === false) continue;
      if (k === 'class') e.className = a[k];
      else if (k === 'text') e.textContent = a[k];
      else if (k === 'style') e.style.cssText = a[k];
      else if (k.slice(0, 2) === 'on') e.addEventListener(k.slice(2), a[k]);
      else e.setAttribute(k, a[k]);
    }
    for (i = 2; i < arguments.length; i++) add(e, arguments[i]);
    return e;
  }
  function num(n) { return Number(n || 0).toLocaleString('en-US'); }
  function plural(n, w, ws) { return num(n) + ' ' + (n === 1 ? w : (ws || w + 's')); }
  function col(r) { return '--c:var(--r' + ((r < 0 ? 8 : r) % 10) + ')'; }
  function repoName(r) { return r >= 0 && IX.repos[r] ? IX.repos[r].n : ''; }
  function repoTag(r) { return r >= 0 && IX.repos.length > 1 ? h('span', { class: 'repo', style: col(r) }, h('i', { class: 'dot' }), repoName(r)) : null; }
  var KIND = { endpoint: 'route', startup: 'start-up', number: 'number', money: 'formula', decision: 'choice' };
  var PLURAL = { page: 'pages', endpoint: 'routes', workflow: 'workflows', job: 'jobs', consumer: 'consumers', process: 'processes',
    command: 'commands', startup: 'start-up code', webhook: 'webhooks', migration: 'migrations', number: 'numbers', money: 'formulas', decision: 'choices' };
  function label(row) {       // [chip text, name]: a route shows its method, a page its path
    var t = row[0], k = row[1], n = row[2], m;
    if (t === 'e' && k === 'endpoint' && (m = /^([A-Z]+) (.+)$/.exec(n))) return [m[1], m[2]];
    if (t === 'e' && k === 'page') return ['page', n.replace(/^page /, '')];
    return [KIND[k] || k || '?', n];
  }
  function chip(row) { return h('span', { class: 'chip ' + (row[0] === 's' ? (row[1] === 'queue' ? 'q' : 's') : row[0]) , text: label(row)[0] }); }
  function href(id) { return (N[id][0] === 'v' ? '#logic/l2/' : '#trace/') + id; }
  function thing(id, opt) {   // a named thing, linked to its own view
    var row = N[id]; opt = opt || {};
    if (!row) return h('span', { class: 'quiet', text: '?' });
    return h('a', { class: 'th', href: opt.href || href(id), title: row[2] }, chip(row), h('span', { class: 'nm', text: label(row)[1] }),
      opt.repo === false ? null : repoTag(row[0] === 's' ? (row[3].length === 1 ? row[3][0] : -1) : row[3]));
  }
  function ev(at, short) {    // an evidence line: small, click copies it
    if (!at) return null;
    return h('button', { class: 'at', type: 'button', title: 'Copy ' + at, text: short ? at.slice(at.indexOf(':') + 1) : at, onclick: function (e) {
      var b = e.currentTarget; e.stopPropagation();
      function done() { b.classList.add('ok'); setTimeout(function () { b.classList.remove('ok'); }, 900); }
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(at).then(done, function () { fallback(); });
      else fallback();
      function fallback() {
        var t = h('textarea', { style: 'position:fixed;opacity:0' }); t.value = at; document.body.appendChild(t); t.select();
        try { document.execCommand('copy'); done(); } catch (x) { /* nothing to do */ } t.remove();
      }
    } });
  }
  function lo(why) { return why ? h('span', { class: 'lo', title: 'Matched loosely: ' + why, text: '~' }) : null; }
  function detail(id) {
    var row = N[id];
    return load(row[0] + row[4]).then(function (c) { return { o: c.i[id] || {}, u: c.u || [] }; });
  }
  function fan(items, cap, word) {      // the first few of many, the rest one click away
    cap = cap || 8;
    if (items.length <= cap + 2) return items;
    var rest = h('div', { hidden: '' }, items.slice(cap));
    var btn = h('button', { class: 'more', type: 'button', text: '+' + num(items.length - cap) + ' ' + (word || 'more'), onclick: function () { rest.hidden = false; btn.remove(); } });
    return [items.slice(0, cap), btn, rest];
  }
  function go(hash) { location.hash = hash; }

  // ---- search ----------------------------------------------------------------------------------------------------------
  var low = null;
  function search(q, types, cap) {
    if (!low) low = N.map(function (r) { return (r[2] + ' ' + (r[0] === 'v' ? (r[5] || '') + ' ' + (r[6] || '') : '')).toLowerCase(); });
    var ws = q.toLowerCase().split(/\s+/).filter(Boolean), out = [];
    if (!ws.length) return out;
    for (var i = 0; i < N.length; i++) {
      var r = N[i], s = low[i], k, hit = true;
      if (types && types.indexOf(r[0]) < 0) continue;
      for (k = 0; k < ws.length; k++) if (s.indexOf(ws[k]) < 0) { hit = false; break; }
      if (!hit) continue;
      var name = r[2].toLowerCase(), p = name.indexOf(ws[0]);
      var score = name === q.toLowerCase() ? 0 : label(r)[1].toLowerCase() === q.toLowerCase() ? 0 : p === 0 ? 1 : p > 0 && /[^a-z0-9]/.test(name[p - 1]) ? 2 : 3;
      out.push([score * 4 + (r[0] === 's' ? 0 : r[0] === 'e' ? 1 : 2), name.length, i]);
    }
    out.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1] || a[2] - b[2]; });
    return out.slice(0, cap || 30).map(function (x) { return x[2]; });
  }
  function hitRow(id) {
    var r = N[id];
    return h('a', { href: href(id) }, chip(r), h('span', { class: 'nm mono', text: label(r)[1] }),
      h('small', {}, r[0] === 'v' ? ((r[5] || '').slice(0, 40) + ' ' + (r[6] || '') + ' ') : '', repoTag(r[0] === 's' ? (r[3].length === 1 ? r[3][0] : -1) : r[3])));
  }
  function wireSearch() {
    var q = document.getElementById('q'), box = document.getElementById('hits'), cur = 0;
    function show() {
      var ids = search(q.value);
      box.textContent = '';
      box.hidden = !q.value.trim();
      if (box.hidden) return;
      if (!ids.length) return add(box, h('p', { text: 'Nothing in the map is named like that.' }));
      ids.forEach(function (id, i) { var a = hitRow(id); if (i === cur) a.className = 'on'; box.appendChild(a); });
    }
    q.addEventListener('input', function () { cur = 0; show(); });
    q.addEventListener('focus', show);
    q.addEventListener('keydown', function (e) {
      var rows = box.querySelectorAll('a');
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        cur = Math.max(0, Math.min(rows.length - 1, cur + (e.key === 'ArrowDown' ? 1 : -1))); show(); e.preventDefault();
      } else if (e.key === 'Enter' && rows[cur]) { go(rows[cur].getAttribute('href')); box.hidden = true; q.blur(); }
      else if (e.key === 'Escape') { box.hidden = true; q.blur(); }
    });
    document.addEventListener('click', function (e) { if (!e.target.closest('.find')) box.hidden = true; else if (e.target.closest('#hits a')) box.hidden = true; });
    document.addEventListener('keydown', function (e) { if (e.key === '/' && document.activeElement !== q && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { q.focus(); e.preventDefault(); } });
  }

  // ---- view 1: the system across repositories ----------------------------------------------------------------------------
  var BK = [['store', 'table', 'tables'], ['queue', 'queue', 'queues'], ['http', 'route called', 'routes called'], ['workflow', 'workflow started', 'workflows started'],
    ['reply', 'request and reply', 'requests and replies'], ['activity', 'activity', 'activities'], ['publish', 'publish', 'publishes']];
  var OUT = [['read, never written', 'Read here, written nowhere here'], ['written only by code no entry point runs', 'Written only by code nothing is seen starting'],
    ['written, never read', 'Written here, read nowhere here'], ['same name, not proven one store', 'Same name in several repositories, not proven the same'],
    ['workflow started, no worker here', 'Workflow started, no worker here'], ['other end not here', 'Calls whose other end is not here'],
    ['outside service', 'Calls to outside services']];
  var SHORT = { m: 'repos write', u: 'no writer here', x: 'writer never started', d: 'no reader here' };
  var FLAG = { m: 'written from more than one repository', u: 'no writer in these repositories', x: 'writer is started by nothing seen',
    d: 'no reader in these repositories', p: 'same name, not proven the same' };
  // Coverage, from the build's own account: one quiet line per repository, read N of M; a figure opens its first unread items.
  var COVW = { entries: ['entry points found', 'Entry points registered in code that the map did not find'], out: ['calls out found', 'Calls out, workflow starts and queue sends the map did not read'],
    sql: ['SQL strings read', 'SQL strings in code not read as a statement'], statements: ['statements read', 'Statements not read'],
    calls: ['calls matched', 'Calls whose other end is not an entry point of the map'], reach: ['entry points reached', 'Entry points with nothing seen behind them'] };
  function coverStrip(sel) {
    if (!IX.cov || !IX.cov.some(function (c) { return c.length; })) return null;
    var keys = (IX.cov.filter(function (c) { return c.length; })[0] || []).map(function (x) { return x[0]; });
    var grid = h('div', { class: 'cov', style: 'grid-template-columns:minmax(80px,1.4fr) repeat(' + keys.length + ',minmax(0,1fr))' },
      h('span', { class: 'ch', text: 'Read by the map' }), keys.map(function (k) { return h('span', { class: 'ch', text: (COVW[k] || [k])[0] }); }));
    IX.cov.forEach(function (cv, r) {
      grid.appendChild(h('span', { class: 'cr', style: col(r), title: repoName(r) }, h('i', { class: 'dot' }), h('span', { text: repoName(r) })));
      keys.forEach(function (k) {
        var x = cv.filter(function (y) { return y[0] === k; })[0], key = 'cov:' + k + ':' + r;
        if (!x) return grid.appendChild(h('span', { class: 'cv', text: '-' }));
        grid.appendChild(h(x[2] > x[1] ? 'a' : 'span', { class: 'cv' + (sel === key ? ' on' : ''), href: x[2] > x[1] ? '#system/' + key : null,
          title: x[2] > x[1] ? (COVW[k] || [k, k])[1] + ': ' + num(x[2] - x[1]) : null, text: num(x[1]) + ' of ' + num(x[2]) }));
      });
    });
    return h('div', { class: 'sheet pad' }, grid);
  }
  function coverPanel(panel, sel) {
    var m = /^cov:(\w+):(\d+)$/.exec(sel), box = h('div', { class: 'pad' });
    panel.appendChild(box);
    if (!m) return;
    return load('cover').then(function (C) {
      var c = ((C[m[2]] || {})[m[1]]) || { items: [], why: {}, total: 0 }, x = (IX.cov[+m[2]] || []).filter(function (y) { return y[0] === m[1]; })[0] || [m[1], 0, 0];
      add(box, [h('a', { class: 'back', href: '#system', text: '‹ All repositories' }), h('h2', { text: (COVW[m[1]] || [m[1], m[1]])[1] }),
        h('p', { class: 'cap' }, repoTag(+m[2]), ' ', h('b', { text: num(x[2] - x[1]) }), ' of ' + num(x[2]), c.items.length < x[2] - x[1] ? ' · the first ' + num(c.items.length) + ' shown' : ''),
        Object.keys(c.why).length ? h('div', { class: 'picks' }, Object.keys(c.why).map(function (w) { return h('span', { class: 'pick' }, h('b', { text: num(c.why[w]) }), w); })) : null]);
      add(box, listOf(c.items.map(function (it) {
        return h('div', { class: 'it' }, h('span', { class: 'nm', title: it[1], text: it[1] || it[2] }), it[2] && it[1] ? h('span', { class: 'n', text: it[2] }) : null, ev(it[0], true));
      }), c.items.map(function (it) { return it.join(' '); })));
    });
  }
  var sysState = { sel: '', kind: '', flag: '', text: '' };

  function bkind(b) { return b.t === 's' ? (b.k === 'queue' ? 'queue' : 'store') : b.k; }
  function order(n, pairs) {       // repositories around the ring: heavy pairs next to each other
    var base = [], best, bestCost = Infinity, w = {};
    for (var i = 0; i < n; i++) base.push(i);
    if (n < 4 || n > 8) return base;
    pairs.forEach(function (p) { var t = 0; for (var k in p.k) t += p.k[k]; w[p.a + '-' + p.b] = Math.log(1 + t); });
    (function perm(arr, rest) {
      if (!rest.length) {
        var cost = 0, pos = {};
        arr.forEach(function (r, i) { pos[r] = i; });
        for (var key in w) { var ab = key.split('-'), d = Math.abs(pos[ab[0]] - pos[ab[1]]); cost += w[key] * (Math.min(d, n - d) - 1); }
        if (cost < bestCost) { bestCost = cost; best = arr.slice(); }
        return;
      }
      rest.forEach(function (r, i) { perm(arr.concat(r), rest.slice(0, i).concat(rest.slice(i + 1))); });
    })([0], base.slice(1));
    return best || base;
  }
  function diagram(root, sel, lit) {
    root.textContent = '';
    var W = root.clientWidth, H = root.clientHeight, n = IX.repos.length;
    var bw = n > 6 ? Math.min(138, W * 0.22) : n > 4 ? Math.min(156, W * 0.26) : Math.min(204, W * 0.32), bh = 78;
    var ord = order(n, IX.pairs), pos = {}, cs = [], ss = [], mc = 0, ms = 0;
    ord.forEach(function (r, i) {
      var a = (-90 - 180 / n + i * 360 / n) * Math.PI / 180;
      cs[i] = n === 1 ? 0 : Math.cos(a); ss[i] = n === 1 ? 0 : Math.sin(a);
      mc = Math.max(mc, Math.abs(cs[i])); ms = Math.max(ms, Math.abs(ss[i]));
    });
    if (n > 4) mc = ms = 1;
    var placed = [];
    ord.forEach(function (r, i) {
      pos[r] = [W / 2 + (mc > 0.01 ? cs[i] / mc : 0) * (W / 2 - bw / 2 - 12), H / 2 + (ms > 0.01 ? ss[i] / ms : 0) * (H / 2 - bh / 2 - 12)];
      placed.push([pos[r][0], pos[r][1], bw / 2, bh / 2]);
    });
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    root.appendChild(svg);
    IX.pairs.forEach(function (p) {
      var a = pos[p.a], b = pos[p.b], total = 0, key = p.a + '-' + p.b, on = sel === 'pair:' + key;
      var off = lit ? !(lit.indexOf(p.a) >= 0 && lit.indexOf(p.b) >= 0) : sel && !on && !(sel === 'repo:' + p.a || sel === 'repo:' + p.b);
      BK.forEach(function (k) { total += p.k[k[0]] || 0; });
      var ln = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      ln.setAttribute('x1', a[0]); ln.setAttribute('y1', a[1]); ln.setAttribute('x2', b[0]); ln.setAttribute('y2', b[1]);
      ln.setAttribute('stroke-width', (1.5 + 2.4 * Math.log(1 + total) / Math.LN10).toFixed(1));
      if (on) ln.setAttribute('class', 'on'); else if (off) ln.setAttribute('class', 'off');
      svg.appendChild(ln);
      var badge = h('a', { class: 'badge' + (on ? ' on' : off ? ' off' : ''), href: on ? '#system' : '#system/pair:' + key, title: repoName(p.a) + ' and ' + repoName(p.b) },
        BK.map(function (k) { return p.k[k[0]] ? h('div', {}, h('b', { text: num(p.k[k[0]]) }), p.k[k[0]] === 1 ? k[1] : k[2]) : null; }));
      root.appendChild(badge);
      var bwid = badge.offsetWidth / 2 + 4, bhei = badge.offsetHeight / 2 + 3, ts = [0.5, 0.42, 0.58, 0.34, 0.66, 0.27, 0.73, 0.2, 0.8], x, y, i, best = Infinity;
      var len = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1, nx = -(b[1] - a[1]) / len, ny = (b[0] - a[0]) / len;
      if (nx * (W / 2 - (a[0] + b[0]) / 2) + ny * (H / 2 - (a[1] + b[1]) / 2) < 0) { nx = -nx; ny = -ny; }
      [0, bhei + 6, 2 * bhei + 8].forEach(function (off) {
        for (i = 0; i < ts.length && best > 0; i++) {
          var tx = a[0] + (b[0] - a[0]) * ts[i] + nx * off, ty = a[1] + (b[1] - a[1]) * ts[i] + ny * off, cover = off * 4;
          placed.forEach(function (q) { cover += Math.max(0, q[2] + bwid - Math.abs(q[0] - tx)) * Math.max(0, q[3] + bhei - Math.abs(q[1] - ty)); });
          if (cover < best) { best = cover; x = tx; y = ty; }
        }
      });
      placed.push([x, y, bwid, bhei]);
      badge.style.left = x + 'px'; badge.style.top = y + 'px';
    });
    IX.repos.forEach(function (r, i) {
      var kinds = Object.keys(r.e).sort(function (a, b) { return r.e[b] - r.e[a]; }).slice(0, bw < 130 ? 2 : bw < 190 ? 3 : 4);
      var p = pos[i];
      root.appendChild(h('a', { class: 'rbox' + (sel === 'repo:' + i || (lit && lit.indexOf(i) >= 0) ? ' on' : lit ? ' off' : ''), href: sel === 'repo:' + i ? '#system' : '#system/repo:' + i,
        style: col(i) + ';left:' + p[0] + 'px;top:' + p[1] + 'px;width:' + bw + 'px' },
        h('b', { text: r.n }),
        h('span', {}, kinds.map(function (k, j) { return [j ? ' · ' : '', h('i', { text: num(r.e[k]) }), ' ' + (r.e[k] === 1 ? (KIND[k] || k) : (PLURAL[k] || k + 's'))]; })),
        h('span', {}, h('i', { text: num(r.s) }), ' stores', r.v ? [' · ', h('i', { text: num(r.v) }), ' values'] : null)));
    });
  }
  function dots(b) {           // who writes (top row, filled) and reads (bottom row, ring), one column per repository
    var g = h('span', { class: 'grid2', title: 'top: writes · bottom: reads' });
    IX.repos.forEach(function (r, i) {
      g.appendChild(h('i', { class: b.w.indexOf(i) >= 0 ? 'dot' : b.wu.indexOf(i) >= 0 ? 'half' : 'none', style: col(i) }));
      g.appendChild(h('i', { class: b.r.indexOf(i) >= 0 || b.ru.indexOf(i) >= 0 ? 'ring' : 'none', style: col(i) }));
    });
    return g;
  }
  function tag(b) {
    var f = (b.f || '').replace('p', '')[0];
    return f ? h('span', { class: f === 'm' || f === 'u' ? 'flag' : 'quiet', title: FLAG[f], text: (f === 'm' ? b.w.length + ' ' : '') + SHORT[f] }) : null;
  }
  function betweenRow(b, sel) {
    var link = '#system/' + (sel || 'all') + '/' + b.id;
    if (b.t === 's') {
      return h('a', { class: 'it', href: link, title: b.n }, dots(b), h('span', { class: 'chip ' + (b.k === 'queue' ? 'q' : 's'), text: b.k }), h('span', { class: 'nm', text: b.n }),
        b.f.indexOf('p') >= 0 ? lo('same name in several repositories, not proven the same') : null, tag(b),
        h('span', { class: 'n', title: 'entry points that write · read', text: num(b.nw) + ' w · ' + num(b.nr) + ' r' }));
    }
    var lab = label(N[b.id] || ['e', 'endpoint', b.n]);
    return h('a', { class: 'it', href: link, title: b.n },
      h('span', { class: 'arrow' }, b.fr.map(function (r) { return h('i', { class: 'dot', style: col(r) }); }), '→', h('i', { class: 'dot', style: col(b.to) })),
      h('span', { class: 'chip', text: b.k === 'workflow' ? 'workflow' : lab[0] }), h('span', { class: 'nm', text: lab[1] }), b.lo ? lo('path only') : null,
      h('span', { class: 'n', text: plural(b.by, 'caller') }));
  }
  function inSel(b, sel) {
    if (!sel || sel === 'all') return true;
    var m = /^(pair|repo):(\d+)(?:-(\d+))?$/.exec(sel);
    if (!m) return true;
    var rs = b.t === 's' ? b.w.concat(b.wu, b.r, b.ru) : b.fr.concat([b.to]);
    if (b.t === 'c' && m[3] != null) return (b.to === +m[2] && b.fr.indexOf(+m[3]) >= 0) || (b.to === +m[3] && b.fr.indexOf(+m[2]) >= 0);
    return rs.indexOf(+m[2]) >= 0 && (m[3] == null || rs.indexOf(+m[3]) >= 0);
  }
  function listPanel(sel) {
    var box = h('div', { class: 'pad' }), st = sysState, m = /^(pair|repo):(\d+)(?:-(\d+))?$/.exec(sel || '');
    var items = IX.between.filter(function (b) { return inSel(b, sel); });
    if (m && m[1] === 'pair') {
      add(box, [h('a', { class: 'back', href: '#system', text: '‹ All repositories' }),
        h('h2', {}, repoTag(+m[2]), ' and ', repoTag(+m[3]))]);
    } else if (m) {
      var r = IX.repos[+m[2]];
      add(box, [h('a', { class: 'back', href: '#system', text: '‹ All repositories' }), h('h2', {}, repoTag(+m[2])),
        h('p', { class: 'cap', text: 'Runs from' }),
        h('div', { class: 'picks' }, Object.keys(r.e).sort(function (a, b) { return r.e[b] - r.e[a]; }).map(function (k) {
          return h('button', { class: 'pick' + (st.kind === 'e:' + k ? ' on' : ''), type: 'button', onclick: function () { st.kind = st.kind === 'e:' + k ? '' : 'e:' + k; st.flag = ''; render(); } },
            h('b', { text: num(r.e[k]) }), r.e[k] === 1 ? (KIND[k] || k) : (PLURAL[k] || k + 's'));
        }))]);
    } else {
      add(box, h('h2', { text: IX.repos.length > 1 ? 'Between repositories' : 'Stores' }));
    }
    if (m && m[1] === 'repo' && st.kind.slice(0, 2) === 'e:') {     // the repository's own pages, routes, jobs ...
      var kind = st.kind.slice(2), rows = [];
      N.forEach(function (row, id) { if (row[0] === 'e' && row[3] === +m[2] && row[1] === kind) rows.push(id); });
      add(box, listOf(rows.map(function (id) { return h('a', { class: 'it', href: '#trace/' + id }, chip(N[id]), h('span', { class: 'nm', text: label(N[id])[1] }),
        N[id][5] ? h('span', { class: 'n', text: plural(N[id][5], 'page') }) : null); }), rows.map(function (id) { return N[id][2]; })));
      return box;
    }
    if (!items.length && IX.repos.length === 1) {                   // one repository: its stores
      N.forEach(function (row, id) { if (row[0] === 's') items.push({ t: 's', id: id, n: row[2], k: row[1], w: [], wu: [], r: [], ru: [], f: row[5], nw: row[6], nr: row[7], one: 1 }); });
    }
    var counts = {}, flags = {};
    items.forEach(function (b) { counts[bkind(b)] = (counts[bkind(b)] || 0) + 1; (b.f || '').split('').forEach(function (f) { flags[f] = (flags[f] || 0) + 1; }); });
    add(box, h('p', { class: 'cap', text: m && m[1] === 'repo' ? 'Shared with other repositories' : 'By kind' }));
    add(box, h('div', { class: 'picks' }, BK.map(function (k) {
      return counts[k[0]] ? h('button', { class: 'pick' + (st.kind === k[0] ? ' on' : ''), type: 'button', onclick: function () { st.kind = st.kind === k[0] ? '' : k[0]; render(); } },
        h('b', { text: num(counts[k[0]]) }), counts[k[0]] === 1 ? k[1] : k[2]) : null;
    })));
    if (Object.keys(flags).length) {
      add(box, h('div', { class: 'picks' }, 'muxdp'.split('').map(function (f) {
        return flags[f] ? h('button', { class: 'pick' + (st.flag === f ? ' on' : ''), type: 'button', onclick: function () { st.flag = st.flag === f ? '' : f; render(); } },
          h('b', { text: num(flags[f]) }), FLAG[f]) : null;
      })));
    }
    items = items.filter(function (b) { return (!st.kind || st.kind.slice(0, 2) === 'e:' || bkind(b) === st.kind) && (!st.flag || (b.f || '').indexOf(st.flag) >= 0); });
    items.sort(function (a, b) { return (a.t === 's' ? 0 : 1) - (b.t === 's' ? 0 : 1) || ((b.f || '').indexOf('m') >= 0) - ((a.f || '').indexOf('m') >= 0) || (b.nw + b.nr || b.by || 0) - (a.nw + a.nr || a.by || 0); });
    if (IX.repos.length > 1) {
      add(box, h('div', { class: 'legend' }, h('span', {}, h('i', { class: 'dot', style: '--c:var(--ink-2)' }), 'writes'), h('span', {}, h('i', { class: 'ring', style: '--c:var(--ink-2)' }), 'reads'),
        h('span', {}, h('i', { class: 'half', style: '--c:var(--ink-2)' }), 'writes, started by nothing seen'), h('span', {}, lo('example'), 'matched by path only')));
    }
    add(box, items.length ? listOf(items.map(function (b) { return b.one ? oneRow(b) : betweenRow(b, sel); }), items.map(function (b) { return b.n; }))
      : h('p', { class: 'empty', text: 'Nothing is shared here.' }));
    return box;
  }
  function oneRow(b) {
    return h('a', { class: 'it', href: '#system/all/' + b.id }, h('span', { class: 'chip ' + (b.k === 'queue' ? 'q' : 's'), text: b.k }), h('span', { class: 'nm', text: b.n }),
      tag(b), h('span', { class: 'n', text: num(b.nw) + ' w · ' + num(b.nr) + ' r' }));
  }
  function listOf(rows, texts) {    // a list with a narrowing box once it is long
    var list = h('div', { class: 'list' }), cap = 300;
    function fill(q) {
      list.textContent = '';
      var shown = 0, hidden = 0;
      rows.forEach(function (r, i) {
        if (q && texts[i].toLowerCase().indexOf(q) < 0) return;
        if (shown < cap) { list.appendChild(r); shown++; } else hidden++;
      });
      if (hidden) list.appendChild(h('p', { class: 'empty', text: num(hidden) + ' more: type to narrow' }));
      if (!shown) list.appendChild(h('p', { class: 'empty', text: 'Nothing matches.' }));
    }
    fill('');
    if (rows.length <= 14) return list;
    var inp = h('input', { class: 'filter', type: 'search', placeholder: 'Narrow ' + num(rows.length), oninput: function () { fill(inp.value.trim().toLowerCase()); } });
    return [inp, list];
  }
  function outPanel(k) {
    var items = IX.outside[OUT[k][0]] || [], box = h('div', { class: 'pad' });
    add(box, [h('a', { class: 'back', href: '#system', text: '‹ All repositories' }), h('h2', { text: OUT[k][1] }),
      h('p', { class: 'cap' }, h('b', { text: num(items.length) }), k < 4 ? ' tables, most depended on first' : ' , most callers first')]);
    add(box, listOf(items.map(function (it) {
      var inner = [it.id != null ? h('span', { class: 'chip s', text: N[it.id] ? N[it.id][1] : 'table' }) : null, h('span', { class: 'nm', text: it.n }),
        (it.r || []).map(function (r) { return h('i', { class: 'dot', style: col(r), title: repoName(r) }); }),
        h('span', { class: 'n', text: it.calls ? plural(it.calls, 'call') : plural(it.by, k === 2 ? 'writer' : k < 4 ? 'reader' : 'caller') })];
      return it.id != null ? h('a', { class: 'it', href: '#system/out:' + k + '/' + it.id }, inner) : h('div', { class: 'it' }, inner, ev(it.at));
    }), items.map(function (it) { return it.n; })));
    return box;
  }
  function systemView(parts) {
    var sel = parts[1] === 'all' ? '' : parts[1] || '', id = parts[2];
    if (sysState.sel !== sel) { sysState.sel = sel; sysState.kind = sysState.flag = ''; }
    var dia = h('div', { id: 'dia', class: 'sheet' + (IX.repos.length === 1 ? ' one' : '') }), panel = h('div', { class: 'sheet panel' });
    var out = h('div', { class: 'sheet pad out' }, h('p', { class: 'cap', text: IX.repos.length === 1 ? 'Ends outside this repository' : 'Ends outside these repositories' }),
      OUT.map(function (o, k) {
        var n = (IX.outside[o[0]] || []).length;
        return n ? h('a', { class: 'row' + (sel === 'out:' + k ? ' on' : ''), href: '#system/out:' + k }, h('b', { text: num(n) }), o[1]) : null;
      }));
    main.textContent = '';
    main.appendChild(h('div', { class: 'sys' }, h('div', { class: 'left' }, dia, out.childNodes.length > 1 ? out : null, coverStrip(sel)), panel));
    var lit = id != null && N[+id] ? [].concat(N[+id][3]) : null;
    if (lit && N[+id][0] === 'e') IX.between.forEach(function (b) { if (b.t === 'c' && b.id === +id) lit = lit.concat(b.fr); });
    diagram(dia, sel, lit);
    if (window.ResizeObserver) { var w0 = dia.clientWidth; new ResizeObserver(function () { if (dia.isConnected && dia.clientWidth !== w0) { w0 = dia.clientWidth; diagram(dia, sel, lit); } }).observe(dia); }
    if (id != null && N[+id]) {
      var box = h('div', { class: 'pad' }, h('a', { class: 'back', href: '#system' + (sel && sel !== 'all' ? '/' + sel : ''), text: '‹ Back to the list' }));
      panel.appendChild(box);
      thingInto(box, +id, true);
    } else if (/^cov:/.test(sel)) return coverPanel(panel, sel);
    else if (/^out:/.test(sel)) panel.appendChild(outPanel(+sel.slice(4)));
    else panel.appendChild(listPanel(sel));
  }

  // ---- a store: every writer and reader, with what starts it ----------------------------------------------------------------
  function entryList(ids) { return fan(ids.map(function (id) { return thing(id, { repo: false }); }), 3, 'more'); }
  function placeRow(p, verb) {
    return h('div', { class: 'pl' }, h('div', { class: 'w' }, p.how ? h('span', { class: 'how', text: p.how.replace(' via queue', '') }) : null, ev(p.at, true), lo(p.lo)),
      h('div', { class: 'by' }, p.by ? entryList(p.by) : h('span', { class: 'quiet', text: (p.fn || []).join(', ') + ' · started by nothing seen' })));
  }
  function whoSide(rows, o, isWrite, isQueue) {
    var by = {}, out = [];
    rows.forEach(function (p) { (by[p.r] = by[p.r] || []).push(p); });
    Object.keys(by).sort(function (a, b) { return by[b].length - by[a].length; }).forEach(function (r) {
      var ps = by[r], ents = {}, plain = [], helpers = [], vq = {};
      ps.forEach(function (p) {
        (p.by || []).forEach(function (e) { ents[e] = 1; });
        if (p.q) (vq[p.q[0]] = vq[p.q[0]] || []).push(p); else if (p.h) helpers.push(p); else plain.push(p);
      });
      var g = h('div', { class: 'rg', style: col(+r) }, h('h4', {}, repoName(+r) || 'not in a repository',
        h('small', { text: plural(ps.length, 'place') + ' · ' + plural(Object.keys(ents).length, 'entry point') })));
      Object.keys(vq).forEach(function (k) {       // written through a queue and the worker that consumes it
        var info = (o.qs || {})[k] || {}, routes = {};
        vq[k].forEach(function (p) { (routes[p.q[1] + '|' + p.q[2]] = routes[p.q[1] + '|' + p.q[2]] || []).push(p); });
        g.appendChild(h('div', { class: 'vq' },
          h('div', { class: 'w' }, h('span', { class: 'how', text: 'insert' }), 'through queue', info.id != null ? thing(info.id, { repo: false }) : h('span', { class: 'mono', text: k }),
            (info.w || []).length ? ['and worker', (info.w || []).map(function (e) { return thing(e, { repo: false }); })] : null),
          Object.keys(routes).map(function (rk) {
            var ps = routes[rk], n = {}, inner = h('div', { hidden: '' }, ps.map(function (p) { return placeRow(p); }));
            ps.forEach(function (p) { (p.by || []).forEach(function (e) { n[e] = 1; }); });
            return [h('div', { class: 'w rt' }, h('span', { class: 'quiet', text: 'routed' }), ev(ps[0].q[1], true), h('span', { class: 'quiet', text: 'inserted' }), ev(ps[0].q[2], true),
              h('button', { class: 'more', type: 'button', text: plural(ps.length, 'publishing place') + ' · ' + plural(Object.keys(n).length, 'entry point'),
                onclick: function () { inner.hidden = !inner.hidden; } })), inner];
          })));
      });
      add(g, fan(plain.map(function (p) { return placeRow(p); }), 12, 'more places'));
      if (helpers.length) {
        var hid = h('div', { hidden: '' }, helpers.map(function (p) { return placeRow(p); }));
        add(g, [h('button', { class: 'more', type: 'button', text: plural(helpers.length, 'helper script or smoke test', 'helper scripts and smoke tests'), onclick: function () { hid.hidden = !hid.hidden; } }), hid]);
      }
      out.push(g);
    });
    if (!out.length) out.push(h('p', { class: 'empty flag', text: isWrite ? (isQueue ? 'No publisher in these repositories' : 'No writer in these repositories') : (isQueue ? 'No consumer in these repositories' : 'No reader in these repositories') }));
    return out;
  }
  function storeInto(box, id, o, stack) {
    var row = N[id], isQ = row[1] === 'queue', flags = row[5] || '';
    var fills = o.w.filter(function (p) { return !/^(ddl|create|alter|drop|truncate|schema)/i.test(p.how || ''); });
    add(box, h('div', { class: 'head' }, chip(row), h('h1', { text: row[2] }), (o.parts || []).length ? h('span', { class: 'quiet', text: (o.eng || []).join(' ') }) : null,
      stack ? h('a', { class: 'more', href: '#trace/' + id, text: 'Open wide ›' }) : null));
    add(box, h('div', { class: 'facts' }, flags.split('').map(function (f) {
      return h('span', { class: f === 'm' || f === 'u' ? 'flag' : 'pick', text: f === 'm' ? 'written from ' + num(new Set(fills.filter(function (p) { return p.by; }).map(function (p) { return p.r; })).size) + ' repositories' : FLAG[f] });
    }), (o.apart || []).map(function (a) { return h('span', { class: 'pick', title: 'kept apart from a table of the same name', text: 'not the same table: ' + a }); })));
    var defs = (o.parts || []).filter(function (p) { return (p.at || []).length; });
    var real = defs.filter(function (p) { return !p.at[0][1]; }), tests = defs.filter(function (p) { return p.at[0][1]; });
    function defLine(p) {
      var rest = p.at.slice(1), more = h('span', { hidden: '' }, rest.map(function (a) { return [ev(a[0]), a[1] ? h('span', { class: 'quiet', text: 'test ' }) : null]; }));
      return h('div', {}, h('span', { class: 'verb', text: p.at[0][1] ? 'named only in tests' : 'defined' }), repoTag(p.r), ev(p.at[0][0]),
        p.cols.length ? h('span', { class: 'quiet', title: p.cols.join(', '), text: plural(p.cols.length, 'column') }) : null,
        rest.length ? h('button', { class: 'more', type: 'button', text: '+' + rest.length + ' more', onclick: function () { more.hidden = !more.hidden; } }) : null, more);
    }
    if (defs.length || (o.src || []).length) {
      var inTests = h('div', { hidden: '' }, tests.map(defLine));
      add(box, h('div', { class: 'trig' }, real.map(defLine), !real.length ? tests.map(defLine) : tests.length ? [h('div', {}, h('button', { class: 'more', type: 'button',
        text: 'also named in tests of ' + plural(tests.length, 'repository', 'repositories'), onclick: function () { inTests.hidden = !inTests.hidden; } })), inTests] : null, (o.src || []).length ? h('div', {}, h('span', { class: 'verb', text: 'built from' }), o.src.map(function (s) { return thing(s, { repo: false }); })) : null));
    }
    add(box, h('div', { class: 'cols' + (stack ? ' stack' : '') },
      h('div', { class: 'col' }, h('h3', {}, isQ ? 'Published by' : 'Written by', h('small', { text: plural(new Set(fills.map(function (p) { return p.r; })).size, 'repository', 'repositories') + ' · ' + plural(row[6], 'entry point') })), whoSide(o.w, o, true, isQ)),
      h('div', { class: 'col' }, h('h3', {}, isQ ? 'Consumed by' : 'Read by', h('small', { text: plural(new Set(o.rd.map(function (p) { return p.r; })).size, 'repository', 'repositories') + ' · ' + plural(row[7], 'entry point') })), whoSide(o.rd, o, false, isQ))));
    if ((o.vals || []).length) add(box, h('div', { class: 'sub' }, h('p', { class: 'cap' }, h('b', { text: num(o.vals.length) }), ' values worked out from it'), fan(o.vals.map(function (v) { return thing(v); }), 10)));
  }

  // ---- view 2: one thing end to end, one hop per line ----------------------------------------------------------------------
  var VERB = { http: 'calls', workflow: 'starts', activity: 'runs', publish: 'publishes', reply: 'asks', task: 'starts', child_workflow: 'starts' };
  function line(o) {
    var kidsBox = h('div', { class: 'kids', hidden: '' }), loaded = false;
    var tw = o.kids ? h('button', { class: 'tw', type: 'button', text: '+', 'aria-label': 'Open', onclick: function () {
      kidsBox.hidden = !kidsBox.hidden; tw.textContent = kidsBox.hidden ? '+' : '−';
      if (!loaded) { loaded = true; kidsBox.appendChild(h('span', { class: 'quiet', text: '…' })); o.kids().then(function (ls) { kidsBox.textContent = ''; add(kidsBox, ls.length ? fan(ls, 8) : h('span', { class: 'quiet', text: o.none || 'nothing further in these repositories' })); }); }
    } }) : h('span', { class: 'tw no' });
    var what = o.id != null ? thing(o.id) : h('span', { class: 'th' }, o.chip ? h('span', { class: 'chip', text: o.chip }) : null, h('span', { class: 'nm', text: o.x || '?' }), o.xr != null ? repoTag(o.xr) : null);
    return h('div', { class: 'nd' },
      h('div', { class: 'ln' }, tw, h('span', { class: 'verb', text: o.verb }), what, o.note ? h('span', { class: 'quiet', text: o.note }) : null, lo(o.lo),
        o.more > 0 ? h('span', { class: 'quiet', text: '+' + num(o.more) + ' more places' }) : null, ev(o.at)),
      (o.th || []).length ? h('div', { class: 'hops' }, o.th.map(function (t) { return h('div', { class: 'hop' }, h('span', { class: 'verb', text: 'through' }), h('span', { class: 'nm', text: t[0] }), ev(t[1])); })) : null,
      kidsBox);
  }
  function hopsOf(th, u) { return (th || []).map(function (i) { return u[i] || ['?', '']; }); }
  function plus(anc, id) { var s = new Set(anc); s.add(id); return s; }
  function upOf(id, anc, nested) {
    return detail(id).then(function (d) {
      var o = d.o, out = [];
      (o['in'] || []).forEach(function (c) {
        out.push(line({ verb: 'called by', id: c.fr, x: c.fn, xr: c.r, chip: 'function', at: c.p[0], more: c.n - 1, lo: c.lo,
          kids: c.fr != null && !anc.has(c.fr) ? function () { return upOf(c.fr, plus(anc, c.fr), true); } : null, none: 'nothing calls it in these repositories' }));
      });
      if (!nested) reads(o, d, anc, out);
      return out;
    });
  }
  function reads(o, d, anc, out) {
    (o.rd || []).forEach(function (x) {
      out.push(line({ verb: 'reads', id: x.s, at: x.p[0].at, more: x.n - 1, th: hopsOf(x.p[0].th, d.u), lo: x.p[0].lo,
        kids: function () { return storeSide(x.s, anc, true); }, none: 'no writer in these repositories' }));
    });
  }
  function downOf(id, anc, nested) {
    return detail(id).then(function (d) {
      var o = d.o, out = [];
      (o.out || []).forEach(function (c) {
        out.push(line({ verb: VERB[c.ck] || 'calls', id: c.to, x: c.x || c.op, chip: c.ck === 'http' ? null : c.ck, at: c.p[0].at, more: c.n - 1, th: hopsOf(c.p[0].th, d.u), lo: c.lo,
          note: c.to == null ? (c.nc ? 'other end not in these repositories' : '') : '',
          kids: c.to != null && !anc.has(c.to) ? function () { return downOf(c.to, plus(anc, c.to), true); } : null, none: 'reads and writes nothing seen' }));
      });
      (o.wr || []).forEach(function (x) {
        var p = x.p[0];
        out.push(line({ verb: /publish/.test(p.how || '') ? 'publishes to' : 'writes', id: x.s, at: p.at, more: x.n - 1, th: hopsOf(p.th, d.u), lo: p.lo,
          note: p.q ? 'through queue ' + p.q[0] : (p.how && !/publish/.test(p.how) ? p.how : ''),
          kids: function () { return storeSide(x.s, anc, false); }, none: 'no reader in these repositories' }));
      });
      if (nested) reads(o, d, anc, out);
      if ((o.vals || []).length) {
        out.push(line({ verb: 'works out', x: plural(o.vals.length, 'value'), kids: function () { return Promise.resolve(o.vals.map(function (v) { return h('div', { class: 'ln' }, h('span', { class: 'tw no' }), thing(v)); })); } }));
      }
      return out;
    });
  }
  function storeSide(id, anc, writers) {     // the entry points on the other side of a store
    return detail(id).then(function (d) {
      var seen = {}, out = [];
      (writers ? d.o.w : d.o.rd).forEach(function (p) {
        if (/^(ddl|create|alter|drop|truncate|schema)/i.test(p.how || '')) return;
        (p.by || []).forEach(function (e) {
          if (seen[e]) return; seen[e] = 1;
          out.push(line({ verb: writers ? 'written by' : 'read by', id: e, at: p.at, lo: p.lo, note: p.q ? 'through queue ' + p.q[0] : (p.h ? 'helper script' : (writers ? p.how : '')),
            kids: anc.has(e) ? null : function () { return writers ? upOf(e, plus(anc, e), true) : downOf(e, plus(anc, e), true); } }));
        });
        if (!p.by) out.push(line({ verb: writers ? 'written by' : 'read by', x: (p.fn || []).join(', '), xr: p.r, chip: 'function', at: p.at, note: 'started by nothing seen' }));
      });
      return out;
    });
  }
  function entryInto(box, id, o, stack) {
    var row = N[id], tr = o.tr || {};
    add(box, h('div', { class: 'head' }, chip(row), h('h1', { text: label(row)[1] }), repoTag(row[3]), ev(o.at), stack ? h('a', { class: 'more', href: '#trace/' + id, text: 'Open wide ›' }) : null));
    var trig = [];
    if (tr.schedule) trig.push(h('div', {}, h('span', { class: 'verb', text: 'runs' }), h('span', { class: 'mono', text: tr.schedule })));
    if (tr.topic) trig.push(h('div', {}, h('span', { class: 'verb', text: 'consumes' }), h('span', { class: 'mono', text: tr.topic })));
    (tr.starts || []).forEach(function (s) {
      trig.push(h('div', {}, h('span', { class: 'verb', text: 'started at' }), ev(s[0]), s[1].length ? [h('span', { class: 'verb', text: 'from' }), s[1].map(ev)] : null,
        s[2] ? [h('span', { class: 'verb', text: 'when' }), h('span', { class: 'mono', text: s[2] })] : null));
    });
    if (tr.command && !(tr.starts || []).length && row[1] !== 'command' && row[1] !== 'startup') trig.push(h('div', {}, h('span', { class: 'verb', text: 'command' }), h('span', { class: 'mono', text: tr.command })));
    if (trig.length) add(box, h('div', { class: 'trig' }, trig));
    var few = (o.rd || []).length + (o.wr || []).length + (o.out || []).length <= 10;
    var up = h('div', { class: 'tree' }), down = h('div', { class: 'tree' }), cols = h('div', { class: 'cols' + (stack ? ' stack' : '') + (few ? '' : ' nohops') },
      h('div', { class: 'col' }, h('h3', {}, 'Leads here', h('small', { text: 'who calls it, what it reads' })), up),
      h('div', { class: 'col' }, h('h3', {}, 'Goes on to', h('small', { text: 'what it calls and writes' })), down));
    add(box, h('div', { class: 'picks' }, h('button', { class: 'pick' + (few ? ' on' : ''), type: 'button', text: 'Functions on the way', onclick: function (e) { cols.classList.toggle('nohops'); e.currentTarget.classList.toggle('on'); } })));
    add(box, cols);
    upOf(id, new Set([id])).then(function (ls) { add(up, ls.length ? fan(ls, 14) : h('p', { class: 'empty', text: row[1] === 'page' ? 'A page: people open it.' : 'Nothing in these repositories calls it, and it reads no store.' })); });
    downOf(id, new Set([id])).then(function (ls) { add(down, ls.length ? fan(ls, 14) : h('p', { class: 'empty', text: 'It calls and writes nothing the map has seen.' })); });
  }
  function thingInto(box, id, stack) {
    var row = N[id];
    if (row[0] === 'v') return valueInto(box, [id]);
    return detail(id).then(function (d) { (row[0] === 's' ? storeInto : entryInto)(box, id, d.o, stack); });
  }
  function traceView(parts) {
    var id = parts[1], box = h('div', { class: 'wrap' });
    main.textContent = '';
    main.appendChild(box);
    if (id != null && N[+id]) { var sheet = h('div', { class: 'sheet pad' }); box.appendChild(sheet); return thingInto(sheet, +id, false); }
    // nothing picked: places to start, in the system's own names
    var inp = h('input', { class: 'filter', type: 'search', placeholder: 'Type a page, route, table, queue or workflow name' }), res = h('div', { class: 'list' });
    inp.addEventListener('input', function () { res.textContent = ''; search(inp.value, ['e', 's'], 60).forEach(function (i) { res.appendChild(h('a', { class: 'it', href: '#trace/' + i }, chip(N[i]), h('span', { class: 'nm', text: label(N[i])[1] }), repoTag(N[i][0] === 's' ? (N[i][3].length === 1 ? N[i][3][0] : -1) : N[i][3]))); }); });
    add(box, h('div', { class: 'sheet pad', style: 'margin-bottom:12px' }, h('p', { class: 'cap', text: 'Trace one thing end to end' }), inp, res));
    var kinds = {}, order = ['page', 'workflow', 'job', 'process', 'consumer'];
    N.forEach(function (r, i) { if (r[0] === 'e' && order.indexOf(r[1]) >= 0) (kinds[r[1]] = kinds[r[1]] || []).push(i); else if (r[0] === 's' && r[1] === 'queue') (kinds.queue = kinds.queue || []).push(i); });
    add(box, h('div', { class: 'start' }, order.concat(['queue']).map(function (k) {
      return kinds[k] ? h('div', { class: 'sheet pad' }, h('p', { class: 'cap' }, h('b', { text: num(kinds[k].length) }), ' ' + (PLURAL[k] || k + 's')),
        listOf(kinds[k].map(function (i) { return h('a', { class: 'it', href: '#trace/' + i }, h('span', { class: 'nm', text: label(N[i])[1] }), IX.repos.length > 1 && N[i][0] === 'e' ? h('i', { class: 'dot', style: col(N[i][3]), title: repoName(N[i][3]) }) : null); }),
          kinds[k].map(function (i) { return N[i][2]; }))) : null;
    })));
  }

  // ---- view 3: the business logic of a value ------------------------------------------------------------------------------
  var KW = /^(FROM|WHERE|GROUP BY|HAVING|ORDER BY|LIMIT|OFFSET|WHEN|[A-Z]+ JOIN|uses|then:|called as)\s+/;
  function norm(k, t) { return k + ':' + t.replace(/\b[A-Za-z_$][\w$]*\.(?=[A-Za-z_$])/g, '').replace(/\s+/g, ' ').toLowerCase(); }
  function flat(o) {          // every clause of a value as [kind, keyword, text, at, depth, read]
    var out = [];
    if (o.fo) out.push(['formula', '=', o.fo[0], o.fo[1], 0]);
    (o.inp || []).forEach(function (i) {
      if (!i[1] || i[1] === i[0]) return;
      var parts = / BETWEEN /.test(i[1]) ? [i[1]] : i[1].split(' WHERE '), start = /\s+from (-?[\d.]+)$/.exec(parts[parts.length - 1]);
      if (start) parts[parts.length - 1] = parts[parts.length - 1].slice(0, start.index);
      out.push(['input', i[0], parts[0], i[2], 0]);
      parts.slice(1).join(' WHERE ').split(' AND ').forEach(function (c) { if (c) out.push(['where', 'WHERE', c, i[2], 1]); });
      if (start && start[1] !== '0') out.push(['start', 'starts at', start[1], i[2], 1]);
    });
    (function walk(cl, depth) {
      (cl || []).forEach(function (c) {
        var m = KW.exec(c[1]), kw = m ? m[1].replace(':', '') : c[0] === 'measure' ? '=' : c[0] === 'in_code' ? 'in code' : c[0] === 'lookup' ? 'const' : c[0];
        out.push([c[0], kw, m ? c[1].slice(m[0].length) : c[1], c[2], depth, c[3]]);
        if (c[4]) walk(c[4], depth + 1);
      });
    })(o.cl, 0);
    (o.rows || []).forEach(function (r) { out.push(['row', 'when', r[0].join(' AND ') + '  →  ' + r[1], r[2], 0]); });
    if (o.dflt) out.push(['default', 'else', o.dflt[0], o.dflt[1], 0]);
    return out;
  }
  function plainName(x) { return String(x).split(/[.#:]/).pop().replace(/([a-z0-9])([A-Z])/g, '$1_$2').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean).join('_'); }
  function named(o) {         // the named steps (functions it uses) and what goes in, in one spelling: for comparing places
    var steps = new Set(), ins = new Set();
    flat(o).forEach(function (c) { if (c[0] === 'helper' && !c[4]) steps.add(plainName(c[2])); });
    (o.inp || []).forEach(function (i) { ins.add(plainName(i[0])); });
    return { steps: steps, ins: ins };
  }
  function valueCol(id, o, others, only, peers) {
    var row = N[id], rows = flat(o);
    var top = [], consts = [];
    rows.forEach(function (c) {
      var key = norm(c[0], c[2]), dif = others.length && others.some(function (s) { return !s.has(key); });
      var el = h('div', { class: 'cl' + (dif ? ' dif' : '') + (c[4] ? (c[4] > 1 ? ' in2' : ' in') : ''), title: dif ? 'not in every place shown' : null },
        h('span', { class: 'kw' + (c[0] === 'input' ? ' name' : ''), text: c[1], title: c[1] }), h('span', { class: 'tx', text: c[2] }), ev(c[3], true));
      if (c[4] && top.length) return top[top.length - 1].inside.push(el);
      var leaf = c[2].split(/[.:]/).pop();        // "uses X" right after the line that calls X says nothing new: its steps go under that line
      if (c[0] === 'helper' && top.length && top[top.length - 1].text.indexOf(leaf + '(') >= 0) return;
      (c[0] === 'lookup' ? consts : top).push({ el: el, inside: [], text: c[2] });
    });
    function fold(items, word) {
      var box = h('div', { hidden: '' }, items);
      return [h('div', { class: 'sub' }, h('button', { class: 'more', type: 'button', text: num(items.length) + ' ' + word, onclick: function () { box.hidden = !box.hidden; } })), box];
    }
    var body = top.map(function (t) {
      if (!t.inside.length) return t.el;
      var box = h('div', { hidden: '' }, t.inside);
      t.el.querySelector('.tx').appendChild(h('button', { class: 'more', type: 'button', text: plural(t.inside.length, 'step') + ' inside', onclick: function () { box.hidden = !box.hidden; } }));
      return [t.el, box];
    });
    if (consts.length) body.push(fold(consts.map(function (t) { return t.el; }), consts.length === 1 ? 'constant' : 'constants'));
    var short = !!o.read || top.length > 18, os = (only || {}).steps || [], oi = (only || {}).inputs || [], lines = [];
    function has(list, x) { return list.some(function (n) { return plainName(n) === plainName(x); }); }
    function alone(sets) { return function (x) { return !!sets && sets.length > 0 && !sets.some(function (st) { return st.has(plainName(x)); }); }; }
    function yes() { return true; }
    if (short) {
      var ins = (o.inp || []).map(function (i) { return i[0]; }), hs = [];
      rows.forEach(function (c) { if (c[0] === 'helper' && !c[4] && hs.indexOf(c[2]) < 0) hs.push(c[2]); });
      if (ins.length) lines.push(['goes in', ins, alone(peers && peers.ins)]);
      if (hs.length) lines.push(['steps', hs, alone(peers && peers.steps)]);
      var reads = oi.filter(function (x) { return !has(ins, x); });
      if (reads.length) lines.push(['reads only here', reads, yes]);
      var dec = (o.rows || []).slice(0, 3).map(function (r) { return ['when', r[0].join(' AND ') + '  →  ' + r[1], r[2]]; }), last = null;
      rows.forEach(function (c) { if (!c[4] && c[3] === o.at && (c[0] === 'measure' || c[0] === 'step' || c[0] === 'formula')) last = c; });
      if (last) dec.push(['gives', last[2], last[3]]);
      var full = h('div', { hidden: '' }, body);
      if (top.length > 6) body = [dec.map(function (d) { return h('div', { class: 'cl' }, h('span', { class: 'kw', text: d[0] }), h('span', { class: 'tx', text: d[1] }), ev(d[2], true)); }),
        h('div', { class: 'sub' }, h('button', { class: 'more', type: 'button', text: 'All ' + plural(top.length, 'step') + (consts.length ? ' and ' + plural(consts.length, 'constant') : ''), onclick: function () { full.hidden = !full.hidden; } })), full];
    } else {
      if (os.length) lines.push(['steps only here', os, yes]);
      if (oi.length) lines.push(['inputs only here', oi, yes]);
    }
    return h('div', { class: 'sheet vcol' },
      h('header', { style: col(row[3]) }, h('div', {}, chip(row), repoTag(row[3]), o.read ? h('span', { class: 'lo', title: 'Read from the code step by step, each step checked against its line', text: 'c' }) : null),
        h('b', { text: row[5] || row[2] }), ev(o.at, true)),
      o.line && rows.length > 1 && !short ? h('p', { class: 'one', text: o.line }) : null,
      lines.length ? h('div', { class: 'sub onlyhere' }, lines.map(function (ln) {
        return h('div', { class: 'only' }, h('span', { class: 'verb', text: ln[0] }), fan(ln[1].map(function (x) {
          var mine = ln[2](x);
          return h('code', { class: mine ? 'on' : '', title: mine ? 'only this place has it' : null, text: x });
        }), 16));
      })) : null,
      rows.length ? body : h('p', { class: 'empty', text: 'No steps of this calculation were read.' }),
      (o.from || []).length ? h('div', { class: 'sub' }, h('p', { class: 'cap', text: 'Data it reads' }), fan(o.from.map(function (s) { return thing(s, { repo: false }); }), 8)) : null,
      (o.shown || []).length ? h('div', { class: 'sub' }, h('p', { class: 'cap' }, 'Used by ', h('b', { text: num(o.shown.length) })), fan(o.shown.map(function (e) { return thing(e, { repo: false }); }), 5)) : null,
      (o.via || []).length ? h('div', { class: 'sub' }, h('p', { class: 'cap' }, 'Called from ', h('b', { text: num(o.via.length) })), fan(o.via.map(function (v) { return h('div', { class: 'hop' }, h('span', { class: 'nm', text: v.by }), ev(v.at)); }), 4)) : null);
  }
  function valueInto(box, ids, all, back) {
    all = all || ids;
    return Promise.all(ids.map(detail)).then(function (ds) {
      var sets = ds.map(function (d) { return new Set(flat(d.o).map(function (c) { return norm(c[0], c[2]); })); });
      box.textContent = '';
      if (back) add(box, h('a', { class: 'back', href: '#logic/l3', text: '‹ Every calculation' }));
      var first = ds[0].o, others = (first.same || []).filter(function (s) { return all.indexOf(s[0]) < 0; });
      var only = ids.map(function () { return { steps: [], inputs: [] }; }), shared = 0;
      if (all.length > 1 || others.length) {
        var same = 0, dif = 0;
        if (ids.length > 1) sets[0].forEach(function (k) { if (sets.slice(1).every(function (s) { return s.has(k); })) same++; });
        shared = same;
        if (ids.length > 1) sets.forEach(function (s, i) { s.forEach(function (k) { if (sets.some(function (t, j) { return j !== i && !t.has(k); })) dif++; }); });
        add(box, h('div', { class: 'sum' }, h('span', {}, h('b', { text: num(all.length + (all.length === 1 ? others.length : 0)) }), ' places calculate this'),
          shared ? [h('span', {}, h('b', { text: num(same) }), ' steps the same'), h('span', { class: dif ? 'flag' : '' }, h('b', { text: num(dif) }), ' differ')]
            : ids.length > 1 ? h('span', { class: 'quiet', text: 'no step in common: compared by the functions and inputs each uses' }) : null,
          ids.length > 1 ? h('span', { class: 'only' }, h('code', { class: 'on', text: 'name' }), h('span', { class: 'quiet', text: 'only that place has it' })) : null));
        var pool = all.length > 1 ? all : [ids[0]].concat(others.map(function (s) { return s[0]; }));
        add(box, h('div', { class: 'picks' }, fan(pool.map(function (v) {
          var on = ids.indexOf(v) >= 0;
          return h('button', { class: 'pick' + (on ? ' on' : ''), type: 'button', title: N[v][5] || N[v][2], onclick: function () {
            var next = on ? ids.filter(function (x) { return x !== v; }) : ids.concat([v]).slice(-4);
            if (next.length) valueInto(box, next, pool, back);
          } }, h('i', { class: 'dot', style: col(N[v][3]) }), (N[v][5] || N[v][2]).slice(0, 40), h('span', { class: 'quiet', text: N[v][6] || '' }));
        }), 14, 'more places')));
        var notes = [];
        ds.forEach(function (d, i) { (d.o.same || []).forEach(function (s) { if (ids.indexOf(s[0]) > i && N[s[0]][3] !== N[ids[i]][3]) s[2].forEach(function (t) { notes.push(t); }); }); });
        var plain = [];
        notes.forEach(function (t) {     // "steps only in A: x, y; only in B: z": each list to the column of that repository
          var m = /^(steps|reads) only in ([^:]+): (.*?); only in ([^:]+): (.*)$/.exec(t);
          if (!m) return plain.indexOf(t) < 0 && plain.push(t);
          [[m[2], m[3]], [m[4], m[5]]].forEach(function (sd) {
            ids.forEach(function (v, i) {
              if (repoName(N[v][3]) !== sd[0] || sd[1] === 'none') return;
              var list = only[i][m[1] === 'steps' ? 'steps' : 'inputs'];
              sd[1].split(', ').forEach(function (x) { if (list.indexOf(x) < 0) list.push(x); });
            });
          });
        });
        if (plain.length) add(box, h('div', { class: 'notes' }, plain.slice(0, 6).map(function (t) { return h('div', { text: t }); })));
      }
      add(box, h('div', { class: 'vcols', style: 'grid-template-columns:repeat(' + ids.length + ',minmax(0,1fr))' }, ds.map(function (d, i) {
        var peers = { steps: [], ins: [] };
        ds.forEach(function (x, j) { if (j !== i) { var nm = named(x.o); peers.steps.push(nm.steps); peers.ins.push(nm.ins); } });
        return valueCol(ids[i], d.o, shared ? sets.filter(function (s, j) { return j !== i; }) : [], only[i], peers);
      })));
    });
  }
  function pickCols(ids, name) {    // up to three places, one per repository first
    var seen = {}, out = [], plain = function (x) { return String(x || '').replace(/[^A-Za-z0-9]/g, '').toLowerCase(); };
    if (name) ids = ids.slice().sort(function (a, b) { return (plain(N[b][2]) === plain(name)) - (plain(N[a][2]) === plain(name)) || a - b; });
    ids.forEach(function (v) { if (out.length < 3 && !seen[N[v][3]]) { seen[N[v][3]] = 1; out.push(v); } });
    ids.forEach(function (v) { if (out.length < Math.min(3, ids.length) && out.indexOf(v) < 0) out.push(v); });
    return out;
  }
  // Three levels, the level in the hash: l1 the overview (every number in plain words, by area or by page), l2 one number
  // (how it is calculated in a few plain lines, where it is used, how its places differ), l3 the same as the code writes it.
  function wordsOf(x) { var leaf = String(x || '').replace(/["`']/g, '').split('.').pop(); return leaf.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_\s]+/g, ' ').trim().toLowerCase(); }
  function cap1(t) { return t ? t.charAt(0).toUpperCase() + t.slice(1) : t; }
  var lastOver = '#logic';      // the overview as it was left (what was open), for the way back from one number
  function levels(box, lv, rest) {
    var tail = rest.length ? '/' + rest.join('/') : '';
    if (lv === 'l1') return;
    add(box, h('div', { class: 'lvb' }, h('a', { class: 'back', href: lastOver, text: '‹ All numbers' }),
      rest.length ? h('div', { class: 'lv' }, h('a', { class: lv === 'l2' ? 'on' : '', href: '#logic/l2' + tail, text: 'In plain words' }),
        h('a', { class: lv === 'l3' ? 'on' : '', href: '#logic/l3' + tail, text: 'In the code' })) : null));
  }
  // The overview: the product's pages, one row each. Opened, a page shows its calculated blocks (chart, table, tile, list), one
  // short line each; its plain lists and forms (rows shown or saved as stored) fold into one row. What is open is kept in the
  // hash (o:e.3.7p: evidence on, page 3 open, page 7 open with its plain blocks), so coming back finds the same list.
  function pageName(p) {
    if (p.from !== 'route' && p.n) return p.n;
    var segs = p.route.split('/').filter(function (x) { return x && !/^[\[{:]/.test(x); });
    return segs.length ? cap1(wordsOf(segs[segs.length - 1].replace(/\.\w+$/, '').replace(/-/g, ' '))) : 'Home';
  }
  function plainWords(n) { return n === 1 ? '1 plain list or form' : num(n) + ' plain lists and forms'; }
  function blockRow(b) {      // a calculated block: its short line; under it, with Evidence on, what the line stands on
    var to = b.v != null ? '#logic/l2/' + b.v : b.r.length ? '#trace/' + b.r[0] : null, line = b.sh || b.says, evd = [];
    if (b.sh && b.sh.toLowerCase().indexOf(b.n.toLowerCase() + ' = ') === 0) line = b.sh.slice(b.n.length + 1);     // its name is already beside it
    if (b.sh && b.says) evd.push(['in full', h('span', { class: 'tx plain', text: b.says })]);
    if (b.said) evd.push(['reason', h('span', { class: 'tx plain', text: b.said })]);
    if (b.ra) evd.push(['disagrees', h('span', { class: 'tx' }, ev(b.ra))]);
    if ((b.ca || []).length) evd.push(['in the page', h('span', { class: 'tx' }, b.ca.map(function (x) { return [h('span', { class: 'quiet', text: x[0] + ' ' }), ev(x[1])]; }))]);
    if ((b.fa || []).length) evd.push(['filled at', h('span', { class: 'tx' }, b.fa.map(function (x) { var i = x.indexOf(' '); return [h('span', { class: 'quiet', text: x.slice(0, i) + ' ' }), ev(x.slice(i + 1))]; }))]);
    if (b.u && b.says) evd.push(['unverified', h('span', { class: 'tx plain', text: b.u })]);
    evd.push(['lines', h('span', { class: 'tx' }, ev(b.at), (b.cites || []).map(function (x) { return ev(x); }))]);
    if ((b.f || []).length) evd.push(['reads', h('span', { class: 'tx only' }, b.f.map(function (x) { return h('code', { text: x }); }))]);
    if ((b.tr || []).length) evd.push(['traced', h('span', { class: 'tx' }, b.tr.map(function (x, i) { return [i ? h('span', { class: 'quiet', text: '→' }) : null, ev(x)]; }))]);
    if (b.v != null || b.r.length) evd.push(['from', h('span', { class: 'tx' }, b.v != null ? thing(b.v, { repo: false }) : null, b.r.map(function (x) { return thing(x, { repo: false }); }))]);
    return [h(to ? 'a' : 'div', { class: 'blk', href: to }, h('span', { class: 'chip k-' + b.k, text: b.k }), h('b', { text: b.n }),
      h('span', { class: 'bl' + (line ? '' : ' quiet'), title: b.said || null }, line || 'Not explained yet: ' + (b.why || 'no reason recorded'),
        line && b.h ? lo('its data is handed down from the page: the line is drawn from the page\'s routes, not checked for this block') : null,
        line && b.u ? h('span', { class: 'flag', title: b.u, text: 'Unverified' }) : null,
        b.dif ? h('span', { class: 'flag', title: 'A number here is calculated in more than one place, and not the same way', text: 'calculated differently elsewhere' }) : null,
        (b.tr || []).length ? h('span', { class: 'tbm', title: 'Which data call feeds it was followed by AI, each step checked against its line: ' + b.tr.join(' → '), text: 'source found by AI' }) : null)),
      h('div', { class: 'bev' }, evd.map(function (x) { return h('div', { class: 'cl' }, h('span', { class: 'kw', text: x[0] }), x[1]); }))];
  }
  function plainRow(b) {      // rows shown or saved as stored: its kind, its name, what it is
    return h(b.r.length ? 'a' : 'div', { class: 'blk pln', href: b.r.length ? '#trace/' + b.r[0] : null }, h('span', { class: 'chip k-' + b.k, text: b.k }), h('b', { text: b.n }),
      h('span', { class: 'bl quiet' }, b.pl || '', b.dif ? h('span', { class: 'flag', title: 'A number here is calculated in more than one place, and not the same way', text: 'calculated differently elsewhere' }) : null, ' ', ev(b.at)));
  }
  function pagesOverview(box, L) {
    lastOver = location.hash || '#logic';
    var c = L.pcov || {}, not = Object.keys(c.not || {}), secs = {}, order = [], open = {}, wrap = h('div', { class: 'l2 noev' });
    ((/\/o:([\w.]*)/.exec(location.hash) || [])[1] || '').split('.').forEach(function (t) {
      var m = /^(\d+)(p?)$/.exec(t);
      if (m) open[m[1]] = m[2] ? 2 : 1; else if (t === 'e') wrap.classList.remove('noev');
    });
    function keep() {
      var t = Object.keys(open).map(function (i) { return i + (open[i] > 1 ? 'p' : ''); });
      if (!wrap.classList.contains('noev')) t.unshift('e');
      lastOver = '#logic/l1' + (t.length ? '/o:' + t.join('.') : '');
      try { history.replaceState(null, '', lastOver); } catch (e) { /* not kept */ }
    }
    var evb = h('button', { class: 'pick' + (wrap.classList.contains('noev') ? '' : ' on'), type: 'button', text: 'Code lines', onclick: function () { wrap.classList.toggle('noev'); evb.classList.toggle('on'); keep(); } });
    var ndif = L.pages.filter(function (p) { return p.dif; }).length, nn = not.reduce(function (n, w) { return n + c.not[w]; }, 0);
    add(box, wrap);
    add(wrap, h('div', { class: 'sum' }, h('span', {}, h('b', { text: num(L.pages.length) }), ' pages'),
      h('span', {}, h('b', { text: num(c.calc) }), ' calculated charts, tables, tiles and lists'),
      h('span', {}, h('b', { text: num(c.lined) }), c.drafts == null ? ' explained in words' : ' supported by code'),
      c.drafts ? h('span', { class: 'flag' }, h('b', { text: num(c.drafts) }), ' unverified') : null,
      ndif ? h('span', { class: 'flag' }, h('b', { text: num(ndif) }), ndif === 1 ? ' page shows a number calculated differently elsewhere' : ' pages show a number calculated differently elsewhere') : null,
      evb, h('a', { class: 'more', href: '#logic/l1/n', text: (L.areas || []).length ? 'All numbers by area ›' : 'All numbers ›' })));
    var why = not.map(function (w) { return num(c.not[w]) + ' ' + w; });
    var cov = h('p', { class: 'quiet covn', title: (why.length ? 'Not explained yet: ' + why.join('; ') + '. ' : '') + 'Plain lists and forms show or save rows as stored (record lists, edit forms, delete buttons): counted, not put in words.' });
    function covLine(all) {       // one line; every reason one click away
      cov.textContent = '';
      add(cov, ['Read ' + num(c.read) + ' of ' + num(c.pages) + ' pages',
        nn ? ' · ' + num(nn) + ' not explained yet (' + (all ? why : why.slice(0, 2)).join(', ') : null,
        !all && why.length > 2 ? [', ', h('button', { class: 'more', type: 'button', text: '+' + (why.length - 2) + ' more ' + (why.length === 3 ? 'reason' : 'reasons'), onclick: function () { covLine(true); } })] : null,
        nn ? ')' : null, ' · ' + num(c.plain) + ' plain lists and forms counted only']);
    }
    covLine(false);
    add(wrap, cov);
    L.pages.forEach(function (p, i) { var k = (p.route.split('/').filter(Boolean)[0] || '').replace(/^[\[{:].*/, ''); if (!secs[k]) { secs[k] = []; order.push(k); } secs[k].push([p, i]); });
    function weight(k) { return secs[k].reduce(function (n, x) { return n + x[0].nc * 1000 + x[0].blocks.length; }, 0); }
    order.sort(function (x, y) { return weight(y) - weight(x); });
    order.forEach(function (k) { secs[k].sort(function (x, y) { return !x[0].nc - !y[0].nc || x[1] - y[1]; }); });      // pages with something calculated first
    var inp = h('input', { class: 'filter', type: 'search', placeholder: 'Narrow ' + num(L.pages.length) + ' pages' }), list = h('div');
    function pageRow(p, i, q) {
      var can = p.blocks.length > 0, body = h('div', { class: 'pgb' }), pg = h('div', { class: 'pg' + (p.nc ? '' : ' nocalc') });
      var hit = q && (pageName(p) + ' ' + p.route).toLowerCase().indexOf(q) < 0 ? p.blocks.filter(function (b) { return b.n.toLowerCase().indexOf(q) >= 0; })[0] : null;
      function show() {
        pg.classList.toggle('open', !!open[i]);
        if (can) row.setAttribute('aria-expanded', open[i] ? 'true' : 'false');
        body.textContent = '';
        if (!open[i]) return;
        var plain = p.blocks.filter(function (b) { return !b.c; }), fold = h('div', { hidden: open[i] > 1 ? null : '' }, plain.map(plainRow));
        var btn = h('button', { class: 'pfold', type: 'button', text: (open[i] > 1 ? '− ' : '+ ') + plainWords(plain.length), onclick: function () {
          open[i] = fold.hidden ? 2 : 1; fold.hidden = !fold.hidden; btn.textContent = (fold.hidden ? '+ ' : '− ') + plainWords(plain.length); keep();
        } });
        add(body, [p.blocks.filter(function (b) { return b.c; }).map(blockRow), plain.length ? [btn, fold] : null]);
      }
      var row = h(can ? 'button' : 'div', { class: 'pgr', type: can ? 'button' : null, 'data-calc': p.nc, 'data-plain': p.np || null, onclick: can ? function () {
        if (open[i]) delete open[i]; else open[i] = 1;
        show(); keep();
      } : null },
        h('span', { class: 'car', text: can ? '▸' : '' }), h('b', { class: 'pgn', text: pageName(p) }),
        h('span', { class: 'pgrt' }, h('span', { class: 'mono quiet', text: p.route }), hit ? h('span', { class: 'quiet', text: ' · has “' + hit.n + '”' }) : null),
        p.nc ? [h('span', { class: 'pgc' }, h('b', { text: num(p.nc) }), ' calculated'),
          h('span', { class: 'pgm' }, p.dif ? h('span', { class: 'flag', title: 'A number on this page is calculated in more than one place, and not the same way', text: 'calculated differently elsewhere' }) : null,
            p.drafts ? h('span', { class: 'flag', text: num(p.drafts) + ' unverified' }) : null,
            p.nt ? h('span', { class: 'tbm nt', title: 'Calculated charts, tables and tiles on this page with no explanation yet: open the page for the reason of each', text: num(p.nt) + ' not explained yet' }) : null)]
          : h('span', { class: 'pgq quiet', text: can ? 'nothing calculated · ' + plainWords(p.np) : 'no chart, table, tile, list or form found in its files' }));
      add(pg, [h('div', { class: 'pgh' }, row, p.id != null ? h('a', { class: 'more', href: '#trace/' + p.id, title: 'What this page calls, reads and writes', text: 'Trace ›' }) : null), body]);
      show();
      return pg;
    }
    function fill(q) {
      list.textContent = '';
      order.forEach(function (k) {
        var ps = secs[k].filter(function (x) { return !q || (pageName(x[0]) + ' ' + x[0].route + ' ' + x[0].blocks.map(function (b) { return b.n; }).join(' ')).toLowerCase().indexOf(q) >= 0; });
        if (!ps.length) return;
        add(list, h('div', { class: 'sheet l1sec' }, h('h3', {}, k ? cap1(wordsOf(k.replace(/-/g, ' '))) : 'Home',
          h('small', { text: plural(ps.length, 'page') + ' · ' + num(ps.reduce(function (n, x) { return n + x[0].nc; }, 0)) + ' calculated' })), ps.map(function (x) { return pageRow(x[0], x[1], q); })));
      });
      if (!list.firstChild) add(list, h('p', { class: 'empty', text: 'No page, route or block is named like that.' }));
    }
    inp.addEventListener('input', function () { fill(inp.value.trim().toLowerCase()); });
    fill('');
    add(wrap, [L.pages.length > 12 ? inp : null, list]);
  }
  // The overview when the product has no pages to hang numbers on (or by choice, #logic/l1/n): every number the code
  // calculates, by product area. In an area the numbers people meet come first (view.py scores them: who sees it, money,
  // a name, a plain sentence); numbers about how the system runs (speed, errors, dates) fold into one row; what only
  // scripts and tests run, and what nothing seen runs, sit last. The best `open` rows are shown, the rest one click away.
  // What is open is kept in the hash (o:a3.a3X.m: area 3 open, its technical rows open, only numbers in several places).
  var TECH = { speed: 'speed', errors: 'errors', load: 'system load', dates: 'dates', counters: 'version counters', database: 'database upkeep', levels: 'subtotal markers' };
  function places(o) {       // what is known about a number worked out in several places, and against a reference the user set
    var n = num(o.ids.length);
    return [o.def === 'departs' ? h('span', { class: 'flag', text: 'differs from your reference' }) : o.def === 'defined' ? h('span', { class: 'okay', text: 'matches your reference' }) : null,
      o.st === 'd' ? h('span', { class: 'flag', text: n + ' places, not the same' })
        : o.st === 'g' ? h('span', { class: 'quiet', title: 'Grouped, ordered or cut differently, or filtered by something set when it runs: open it to compare', text: n + ' places' })
          : o.st === 's' ? h('span', { class: 'quiet', title: 'No difference found between them', text: n + ' places, same' }) : null];
  }
  function numberRow(o, twice) {
    var first = (o.e || []).length ? N[o.e[0]] : null;
    return h('a', { class: 'nb', href: '#logic/l2/' + o.lead },
      h('span', { class: 'nbn' + (o.un ? ' un' : ''), title: o.un ? 'The code gives this number no name: this is what calculates it' : null },
        h('b', { text: o.un ? 'in ' + o.n.charAt(0).toLowerCase() + o.n.slice(1) : o.n }), twice && o.fn ? h('span', { class: 'quiet', text: 'in ' + o.fn }) : null,
        o.t ? h('span', { class: 'quiet', text: TECH[o.t] || o.t }) : null, places(o)),
      h('span', { class: 'nby' }, o.says ? h('span', { text: o.says }) : null, o.fx ? h('code', { title: 'As the code writes it', text: o.fx }) : o.says ? null : h('span', { class: 'quiet', text: 'Open it to see the code.' }),
        o.st === 'd' && o.dif ? h('span', { class: 'nbd', text: o.dif.replace(/^The places differ/, 'They differ') }) : null),
      h('span', { class: 'nbw' }, first ? [chip(first), h('span', { class: 'nm', title: first[2], text: label(first)[1] }), o.ne > 1 ? h('span', { text: '+' + num(o.ne - 1) }) : null] : null,
        IX.repos.length > 1 ? o.r.map(function (r) { return h('i', { class: 'dot', style: col(r), title: repoName(r) }); }) : null));
  }
  function overview(box, L, numbers) {
    if ((L.pages || []).length && !numbers) return pagesOverview(box, L);
    lastOver = location.hash || '#logic';
    var rows = L.rows || [], A = L.areas || [], secs = {}, order = [], open = {}, tech = {}, only = '', top = new Set(), left = L.open == null ? 40 : L.open;
    ((/\/o:([\w.]*)/.exec(location.hash) || [])[1] || '').split('.').forEach(function (t) {
      if (t === 'm' || t === 'd') only = t; else if (/X$/.test(t)) tech[t.slice(0, -1)] = 1; else if (t) open[t] = 1;
    });
    function keep() {
      var t = Object.keys(open).concat(Object.keys(tech).map(function (k) { return k + 'X'; }));
      if (only) t.push(only);
      lastOver = '#logic/l1' + (numbers ? '/n' : '') + (t.length ? '/o:' + t.join('.') : '');
      try { history.replaceState(null, '', lastOver); } catch (e) { /* not kept */ }
    }
    function main(o) { return !o.t || o.st === 'd'; }
    rows.forEach(function (o) {       // sections: an area, a part of the product's pages (maps with no areas), no entry point, tooling
      var k = o.tl ? 'T' : o.a >= 0 && A[o.a] ? 'a' + o.a : o.ne ? 's' + (o.sec || '').replace(/\W+/g, '_') : 'N';
      if (!secs[k]) { secs[k] = { k: k, rows: [], n: o.tl ? 'Only in scripts and tests' : k === 'N' ? 'Not linked to an endpoint, job or command' : k.charAt(0) === 'a' ? A[o.a].n : cap1(o.sec) || 'Numbers',
        says: o.tl ? 'Run by tests, helper scripts and build tooling, not by the product.' : k === 'N' ? 'Found in the code. The map did not see what runs them.' : k.charAt(0) === 'a' ? A[o.a].says : '',
        r: k.charAt(0) === 'a' ? A[o.a].r : -1 }; order.push(k); }
      secs[k].rows.push(o);
      if (!o.tl && main(o) && left > 0) { top.add(o); left--; }       // rows come best first
    });
    order.forEach(function (k) { var s = secs[k]; s.main = s.rows.filter(main); s.rank = k === 'T' ? 2 : k === 'N' ? 1 : 0; });
    order.sort(function (x, y) { return secs[x].rank - secs[y].rank || secs[y].main.length - secs[x].main.length || secs[y].rows.length - secs[x].rows.length; });
    var prod = rows.filter(function (o) { return !o.tl; }), multi = prod.filter(function (o) { return o.ids.length > 1; }), dif = prod.filter(function (o) { return o.st === 'd'; });
    var said = rows.filter(function (o) { return o.says; }).length, all = (L.parsed || 0) + (L.read || 0), list = h('div');
    function pick(key, n, words, flag) {
      return h('button', { class: 'pick' + (flag ? ' dif' : '') + (only === key ? ' on' : ''), type: 'button', title: 'Show only these', onclick: function () { only = only === key ? '' : key; keep(); fill(); } }, h('b', { text: num(n) }), words);
    }
    var sum = h('div', { class: 'sum' });
    function head() {
      sum.textContent = '';
      add(sum, [h('span', {}, h('b', { text: num(prod.length) }), prod.length === 1 ? ' number your product calculates' : ' numbers your product calculates'),
        A.length ? h('span', {}, h('b', { text: num(order.filter(function (k) { return k.charAt(0) === 'a'; }).length) }), ' areas') : null,
        multi.length ? pick('m', multi.length, ' calculated in more than one place') : null,
        dif.length ? pick('d', dif.length, ' of them not the same way', true) : null,
        (L.pages || []).length ? h('a', { class: 'more', href: '#logic/l1', text: '‹ By page' }) : null,
        h('a', { class: 'more', href: '#logic/l3', text: 'Every calculation, as written ›' })]);
    }
    add(box, [sum, h('p', { class: 'quiet covn', title: 'A number is one row however many places calculate it. Places are compared only where the map could read their conditions: a filter filled in when the query runs is not compared.' },
      'Read ' + num(all) + ' calculations in SQL and page templates: ' + num(rows.length) + ' numbers here' + (rows.length > prod.length ? ', ' + num(rows.length - prod.length) + ' of them only in scripts and tests' : '') + (L.spots ? ', ' + num(L.spots) + ' unnamed spots in page templates left out' : '')
      + ' · ' + num(said) + ' in plain words, ' + num(rows.length - said) + ' as the code writes them · '
      + (L.read ? num(L.read) + ' read from application code' : 'logic written in application code was not read in this build'))]);
    if (!rows.length) { add(box, h('p', { class: 'empty', text: 'No calculation was found in the SQL and page templates the map read.' })); return; }
    var inp = h('input', { class: 'filter', type: 'search', placeholder: 'Find a number by name, table, endpoint or words' }), q = '', tm = 0;
    function text(o) { return o.q || (o.q = [o.n, o.says, o.fx || '', o.fn || '', TECH[o.t] || '', (o.e || []).map(function (e) { return N[e][2]; }).join(' ')].join(' ').toLowerCase()); }
    function section(k) {
      var s = secs[k], names = {}, hit = q || only, shown, rest, more = [];
      s.rows.forEach(function (o) { names[o.n] = (names[o.n] || 0) + 1; });
      if (hit) {
        shown = s.rows.filter(function (o) { return (!q || text(o).indexOf(q) >= 0 || s.n.toLowerCase().indexOf(q) >= 0) && (!only || (only === 'd' ? o.st === 'd' : o.ids.length > 1)); });
        if (!shown.length) return null;
        rest = [];
      } else {
        shown = open[k] ? s.main : s.main.filter(function (o, i) { return top.has(o) || (k !== 'T' && i < 3); });
        rest = s.rows.filter(function (o) { return !main(o); });
        if (shown.length < s.main.length) more.push(h('button', { class: 'pfold mo', type: 'button', text: (shown.length ? '+ ' + num(s.main.length - shown.length) + ' more' : 'Show ' + plural(s.main.length, 'number')),
          onclick: function () { open[k] = 1; keep(); fill(); } }));
        if (rest.length) {
          var kinds = {}, on = !!tech[k];
          rest.forEach(function (o) { kinds[o.t] = (kinds[o.t] || 0) + 1; });
          more.push(h('button', { class: 'pfold', type: 'button', 'aria-expanded': on ? 'true' : 'false', onclick: function () { if (on) delete tech[k]; else tech[k] = 1; keep(); fill(); } },
            (on ? '− ' : '+ ') + plural(rest.length, 'technical number') + ': ',
            Object.keys(kinds).sort(function (x, y) { return kinds[y] - kinds[x]; }).map(function (t) { return num(kinds[t]) + ' ' + (TECH[t] || t); }).join(' · ')));
          if (on) more.push(rest.map(function (o) { return numberRow(o, names[o.n] > 1); }));
        }
      }
      return h('div', { class: 'sheet l1sec' }, h('div', { class: 'nh' }, h('b', { text: s.n }), repoTag(s.r), h('span', { class: 'ns', title: s.says || null, text: s.says }),
        h('span', { class: 'nc' }, h('b', { text: num(hit ? shown.length : s.rows.length) }), hit ? ' of ' + plural(s.rows.length, 'number') : s.rows.length === 1 ? ' number' : ' numbers')),
        shown.map(function (o) { return numberRow(o, names[o.n] > 1); }), more);
    }
    function fill() {
      head();
      list.textContent = '';
      add(list, order.map(section));
      if (!list.firstChild) add(list, h('p', { class: 'empty', text: q ? 'No number, table or endpoint has those words.' : 'None.' }));
    }
    inp.addEventListener('input', function () { clearTimeout(tm); tm = setTimeout(function () { q = inp.value.trim().toLowerCase(); fill(); }, 120); });
    fill();
    add(box, [rows.length > 12 ? inp : null, list]);
  }
  function ruleInto(box, id, all, L) {
    return detail(id).then(function (d) {
      var o = d.o, near = all ? all.filter(function (x) { return x !== id; }) : (o.same || []).filter(function (x) { return x[1] === 'name' || !x[2].length; }).map(function (x) { return x[0]; });
      var ids = [id].concat(pickCols(near, N[id][2]).slice(0, 3));
      return Promise.all(ids.map(detail)).then(function (ds) {
        var sm = o.sum || {}, row = N[id], wrap = h('div', { class: 'sheet pad l2 noev' }), steps = flat(o).length;
        var mine = ((L || {}).rows || []).filter(function (r) { return r.ids.indexOf(id) >= 0 || (r.also || []).indexOf(id) >= 0; })[0] || {};        // its row on the overview: the same name here
        var twins = [mine.lead].concat(mine.also || []).filter(function (v) { return v != null && v !== id && near.indexOf(v) < 0; });        // written out again in the same file, word for word
        var evb = h('button', { class: 'pick', type: 'button', text: 'Code lines', onclick: function () { wrap.classList.toggle('noev'); evb.classList.toggle('on'); } });
        box.textContent = '';
        box.appendChild(wrap);
        add(wrap, h('div', { class: 'head' }, h('h1', { class: 'plainh', text: mine.n || cap1(wordsOf(row[2])) }),
          mine.un ? h('span', { class: 'quiet', text: 'no name in the code: named by what calculates it' }) : null,
          near.length ? h('span', { class: 'quiet', text: 'calculated in ' + plural(1 + near.length, 'place') + (IX.repos.length > 1 ? ' in ' + plural(new Set([id].concat(near).map(function (v) { return N[v][3]; })).size, 'repository', 'repositories') : '') }) : null,
          o.npg ? h('span', { class: 'quiet', text: 'shown on ' + plural(o.npg, 'page') }) : null, evb));
        add(wrap, sm.says ? h('p', { class: 'says' }, sm.says, ' ', (sm.cites || []).map(function (x) { return ev(x); }))
          : h('p', { class: 'says quiet', text: steps ? 'Not put in plain words yet. This is the calculation as the code writes it:' : 'The code that calculates it was not read.' }));
        if (!sm.says && o.line) add(wrap, h('p', { class: 'one asis', text: o.line }));
        var left = h('div', { class: 'col' }), right = h('div', { class: 'col' }), below = h('div', { class: 'col btw' });
        add(wrap, [h('div', { class: 'cols' }, left, right), below]);
        // how it is calculated, in a few plain lines (a line said twice is shown once)
        var lines = [], said = {};
        (sm.plain || []).forEach(function (c) { if (!said[c[0] + '|' + c[1]]) { said[c[0] + '|' + c[1]] = 1; lines.push([c[0], c[1], c[2] ? [c[2]] : []]); } });
        if (!lines.length && sm.found === 'read') {
          if ((o.inp || []).length) lines.push(['goes in', o.inp.map(function (i) { return wordsOf(i[0]); }).join(', '), []]);
          (sm.aspects || []).forEach(function (x) { if (x.has === 'yes' || x.has === 'differs') lines.push(['applies', x.name + (x.note ? ': ' + x.note : ''), x.cites || []]); });
          (sm.aspects || []).forEach(function (x) { if (x.has === 'no') lines.push(['leaves out', x.name, []]); });
        }
        add(left, [h('h3', { text: 'How it is calculated' }), lines.length ? lines.map(function (c) {
          return h('div', { class: 'cl' }, h('span', { class: 'kw', text: c[0] }), h('span', { class: 'tx plain', text: c[1] }), c[2].map(function (x) { return ev(x); }));
        }) : h('p', { class: 'empty' }, 'No plain lines for this one. ', h('a', { class: 'more', href: '#logic/l3/' + id, text: 'See it in the code ›' }))]);
        // where the places differ, by aspect
        if (ids.length > 1) {
          var names = [], cell = ds.map(function (x) { var m = {}; ((x.o.sum || {}).aspects || []).forEach(function (a) { m[a.name] = a; if (names.indexOf(a.name) < 0) names.push(a.name); }); return m; });
          var dif = ds.map(function (x) { return (x.o.sum || {}).differs; }).filter(Boolean)[0];
          var grid = h('div', { class: 'asp', style: 'grid-template-columns:minmax(120px,1.5fr) repeat(' + ids.length + ',minmax(0,1fr))' }, h('span'),
            ids.map(function (v) {
              var twice = ids.filter(function (x) { return N[x][3] === N[v][3]; }).length > 1;
              return h('span', { class: 'ah', style: col(N[v][3]) }, h('i', { class: 'dot' }), h('span', {}, IX.repos.length > 1 ? repoName(N[v][3]) : '', twice ? h('small', { text: ' ' + (N[v][5] || N[v][2]) }) : null));
            }));
          names.forEach(function (nm) {
            grid.appendChild(h('span', { class: 'an', text: nm }));
            cell.forEach(function (m) {
              var x = m[nm] || { has: 'unknown' };
              grid.appendChild(h('span', { class: 'ac ' + x.has }, h('b', { text: x.has === 'unknown' ? 'not known' : x.has }), x.note ? ' ' + x.note : '', (x.cites || []).map(function (y) { return ev(y); })));
            });
          });
          add(below, [h('h3', { text: 'How the places compare' }), dif ? h('p', { class: mine.st === 'd' ? 'l1d' : 'quiet', text: dif.replace(/^The places differ/, 'They differ') }) : null,
            names.length ? grid : h('p', { class: 'empty', text: dif ? '' : 'No difference found between these places.' }),
            near.length + 1 > ids.length ? h('p', { class: 'quiet' }, plural(near.length + 1 - ids.length, 'more place') + ': ', h('a', { class: 'more', href: '#logic/l3/' + id, text: 'compare them in the code ›' })) : null]);
        }
        // where it is used, what it reads, where it is in the code
        var used = (o.shown || []).concat((o.pg || []).filter(function (x) { return (o.shown || []).indexOf(x) < 0; }));
        add(right, [h('h3', {}, 'Where it is used', used.length ? h('small', { text: ' ' + num(Math.max(used.length, (o.shown || []).length)) }) : null),
          used.length ? h('div', { class: 'uses' }, fan(used.map(function (x) { return thing(x, { repo: false }); }), 6)) : h('p', { class: 'empty', text: 'The map did not see an endpoint, page, job or command that runs it.' })]);
        if ((o.from || []).length) add(right, [h('h3', { text: 'Data it reads' }), h('div', { class: 'uses' }, fan(o.from.map(function (x) { return thing(x, { repo: false }); }), 6))]);
        add(right, [h('h3', { text: 'In the code' }), [id].concat(near, twins).slice(0, 12).map(function (v) {
          return h('a', { class: 'it', href: '#logic/l3/' + v }, repoTag(N[v][3]), h('span', { class: 'nm', text: N[v][5] || N[v][2] }), h('span', { class: 'n', text: N[v][6] || '' }));
        })]);
        // a reference the user set for it (codecop arch define): shown when there is one; how to set one stays behind a click
        var df = o.def, cmd = ev('codecop arch define "' + (o.id || '') + '"');
        if (cmd) cmd.classList.add('keep');
        if (df) add(right, [h('h3', { text: 'Your reference' }),
          h('p', {}, h('span', { class: /^depart/.test(df.st) ? 'flag' : 'okay', text: df.st === 'definition' ? 'This place is the reference you set' : /^depart/.test(df.st) ? 'Differs from the reference you set' : /^conform/.test(df.st) ? 'Matches the reference you set' : df.st }),
            df.name ? h('span', { class: 'quiet', text: ' ' + df.name }) : null),
          (df.cl || []).map(function (c) { var k = c.split(': ')[0]; return h('div', { class: 'cl' }, h('span', { class: 'kw', text: k }), h('span', { class: 'tx', text: c.slice(k.length + 2) })); }),
          (df.diffs || []).map(function (x) { return h('div', { class: 'cl dif' }, h('span', { class: 'kw', text: 'differs' }), h('span', { class: 'tx', text: x })); })]);
        else {
          var how = h('div', { hidden: '' }, h('p', { class: 'quiet', text: 'Mark this place as the reference. Every other place that calculates this number is then checked against it, and a change that moves away from it is reported. Run:' }), cmd);
          add(right, [h('p', { class: 'refq' }, h('button', { class: 'more', type: 'button', text: 'Keep this number the same everywhere ›', onclick: function () { how.hidden = !how.hidden; } })), how]);
        }
      });
    });
  }
  function logicView(parts) {
    var has = /^l[123]$/.test(parts[1] || ''), lv = has ? parts[1] : parts[1] == null ? 'l1' : 'l3', rest = parts.slice(has ? 2 : 1);
    var box = h('div', { class: 'wrap' }), body = h('div');
    main.textContent = '';
    main.appendChild(box);
    return load('logic').then(function (L) {
      var g = rest[0] === 'g' ? L.groups[+rest[1]] : null, id = !g && rest[0] != null && N[+rest[0]] && N[+rest[0]][0] === 'v' ? +rest[0] : null;
      if (!g && id == null) rest = [];
      levels(box, rest.length || lv !== 'l2' ? lv : 'l1', rest);
      box.appendChild(body);
      if (lv === 'l1' || (lv === 'l2' && !rest.length)) return overview(body, L, parts[2] === 'n');
      if (lv === 'l2' && !g) g = L.groups.filter(function (x) { return x.ids.indexOf(id) >= 0; })[0];      // every place of its group, not only its direct pairs
      if (lv === 'l2') return ruleInto(body, id != null ? id : pickCols(g.ids, g.n)[0], g ? g.ids : null, L);
      if (g) return valueInto(body, pickCols(g.ids, g.n), g.ids, false);
      if (id != null) {
        return detail(id).then(function (d) {
          var near = (d.o.same || []).filter(function (x) { return x[1] === 'name' || !x[2].length; }).map(function (x) { return x[0]; });
          return valueInto(body, pickCols([id].concat(near)), near.length ? [id].concat(near) : null, false);
        });
      }
      box = body;
      var kinds = {}, vals = [], rank = {};
      (L.rows || []).forEach(function (o, i) { o.ids.forEach(function (v) { rank[v] = i; }); });      // rows come best first
      N.forEach(function (r, i) { if (r[0] === 'v') { kinds[r[1]] = (kinds[r[1]] || 0) + 1; vals.push(i); } });
      vals.sort(function (a, b) { return (rank[a] == null ? 1e9 : rank[a]) - (rank[b] == null ? 1e9 : rank[b]) || a - b; });
      add(box, h('div', { class: 'sum' }, h('span', {}, h('b', { text: num(vals.length) }), ' calculations, as the code writes them'),
        Object.keys(kinds).map(function (k) { return h('span', {}, h('b', { text: num(kinds[k]) }), ' ' + (PLURAL[k] || k)); }),
        h('span', { class: 'quiet', text: L.read ? num(L.parsed) + ' read from SQL and page templates · ' + num(L.read) + ' read from application code' + (L.in_code ? ' · ' + num(L.in_code) + ' not read yet' : '')
          : 'All read from SQL and page templates. Logic written in application code was not read in this build.' })));
      var pick = '', list = h('div', {});
      function fill() {
        list.textContent = '';
        var rows = vals.filter(function (i) { return !pick || N[i][1] === pick; });
        add(list, listOf(rows.map(function (i) { return h('a', { class: 'it', href: '#logic/l3/' + i }, chip(N[i]), h('span', { class: 'nm', text: N[i][5] || N[i][2] }), h('span', { class: 'n', text: N[i][6] || '' }), IX.repos.length > 1 ? h('i', { class: 'dot', style: col(N[i][3]), title: repoName(N[i][3]) }) : null); }),
          rows.map(function (i) { return N[i][2] + ' ' + (N[i][5] || ''); })));
      }
      var picks = h('div', { class: 'picks' }, Object.keys(kinds).map(function (k) {
        return h('button', { class: 'pick', type: 'button', text: PLURAL[k] || k, onclick: function (e) { pick = pick === k ? '' : k; picks.querySelectorAll('.pick').forEach(function (b) { b.classList.toggle('on', b === e.currentTarget && pick === k); }); fill(); } });
      }));
      fill();
      add(box, h('div', { class: 'lg' },
        h('div', { class: 'sheet pad' }, h('p', { class: 'cap' }, h('b', { text: num(L.groups.length) }), ' calculated in more than one place'),
          L.groups.length ? listOf(L.groups.map(function (g, i) {
            return h('a', { class: 'it', href: '#logic/l3/g/' + i }, h('span', { class: 'chip v', text: KIND[g.k] || g.k }), h('span', { class: 'nm', text: g.n }),
              g.r.map(function (r) { return h('i', { class: 'dot', style: col(r), title: repoName(r) }); }),
              h('span', { class: 'n', text: plural(g.ids.length, 'place') + ' · ' + (g.by === 'name' ? 'same name' : 'same formula') }));
          }), L.groups.map(function (g) { return g.n; })) : h('p', { class: 'empty', text: 'None found: no two places share a name or a formula.' })),
        h('div', { class: 'sheet pad' }, h('p', { class: 'cap', text: 'Every calculation' }), picks, list)));
    });
  }
  // ---- areas: what the product does, in three levels -------------------------------------------------------------------
  // Areas (one sentence each) → an area's entry points, one line each: what it takes in → works out → where it goes →
  // an entry point's code (Trace). What is open is kept in the hash (#areas/o:e.3.7: evidence on, areas 3 and 7 open).
  function lineCells(l) {
    return h('span', { class: 'eln' }, h('span', { class: 'et', text: l[0] || '—' }), h('span', { class: 'ar', text: '→' }),
      h('span', { class: 'ew', text: l[1] }), h('span', { class: 'ar', text: '→' }), h('span', { class: 'eg', text: l[2] || '—' }));
  }
  function entryRow(i, D, idle) {
    var l = D.lines[i], r = N[i] || ['e', '', '?'], why = l && !l[1] ? l[4] : null;
    var body = l && l[1] ? lineCells(l) : h('span', { class: 'bl quiet', text: idle[i] ? 'Seen doing no work: reads, writes and works out nothing the map found'
      : why ? 'No line: ' + (why === 'rejected' ? 'the answer cited code outside this entry point, or was not plain words' : why) : 'Not read into a line yet' });
    return [h('a', { class: 'blk ent', href: '#trace/' + i }, h('span', { class: 'chip', text: r[1] || 'entry' }), h('b', { class: 'mono', text: r[2] }), body),
      l && l[1] ? h('div', { class: 'bev' }, h('div', { class: 'cl' }, h('span', { class: 'kw', text: 'lines' }), h('span', { class: 'tx' }, (l[3] || []).map(function (x) { return ev(x); })))) : null];
  }
  function areasView(parts) {
    var box = h('div', { class: 'wrap' }), wrap = h('div', { class: 'l2 noev' }), open = {};
    main.textContent = '';
    main.appendChild(box);
    ((/\/o:([\w.]*)/.exec(location.hash) || [])[1] || '').split('.').forEach(function (t) { if (/^\d+$/.test(t)) open[t] = 1; else if (t === 'e') wrap.classList.remove('noev'); });
    function keep() {
      var t = Object.keys(open);
      if (!wrap.classList.contains('noev')) t.unshift('e');
      try { history.replaceState(null, '', '#areas' + (t.length ? '/o:' + t.join('.') : '')); } catch (e) { /* not kept */ }
    }
    return load('areas').then(function (D) {
      var A = D.areas, idle = {}, work = 0, lined = 0, none = 0, tool = 0, all = 0;
      D.idle.forEach(function (i) { idle[i] = 1; });
      A.forEach(function (a) {
        a.ids = [].concat.apply([], a.parts.map(function (p) { return p.e; }));
        a.lined = a.ids.filter(function (i) { return D.lines[i] && D.lines[i][1]; }).length;
        all += a.ids.length;
        if (a.tool) { tool += a.ids.length; return; }
        work += a.ids.filter(function (i) { return !idle[i]; }).length;
        lined += a.lined;
        none += a.ids.filter(function (i) { return D.lines[i] && !D.lines[i][1]; }).length;
      });
      add(box, wrap);
      if (!A.length) { add(wrap, h('p', { class: 'empty', text: 'This map has no areas. Build it again with this version of codecop.' })); return; }
      var evb = h('button', { class: 'pick' + (wrap.classList.contains('noev') ? '' : ' on'), type: 'button', text: 'Evidence', onclick: function () { wrap.classList.toggle('noev'); evb.classList.toggle('on'); keep(); } });
      add(wrap, h('div', { class: 'sum' }, h('span', {}, h('b', { text: num(A.filter(function (a) { return !a.tool; }).length) }), D.by === 'model' ? ' areas by purpose' : ' areas by folder'),
        h('span', {}, h('b', { text: num(all - tool) }), ' entry points'), h('span', {}, h('b', { text: num(lined) }), ' with a line'), evb));
      add(wrap, h('p', { class: 'quiet covn', title: 'An entry point does work when the map saw it read a store, write one or work out a value. A line is kept only when it cites that entry point\'s own code.' },
        'Lines on ' + num(lined) + ' of ' + num(work) + ' entry points that do work · ' + num(none) + ' without a line, each with its reason · ' + num(all - tool - work) + ' seen doing no work · ' + num(tool) + ' build, test and ship, not read'));
      var to = {};
      D.hands.forEach(function (x) { (to[x[0]] = to[x[0]] || []).push(x); });
      var secs = {}, order = [];
      A.forEach(function (a, i) { var k = a.tool ? 'tool' : String(a.r); if (!secs[k]) { secs[k] = []; order.push(k); } secs[k].push(i); });
      order.sort(function (x, y) { return (x === 'tool') - (y === 'tool'); });
      var inp = h('input', { class: 'filter', type: 'search', placeholder: 'Narrow ' + num(all) + ' entry points by name, area or line' }), list = h('div');
      function text(i) { var l = D.lines[i]; return ((N[i] || [])[2] + ' ' + (l ? l.slice(0, 3).join(' ') : '')).toLowerCase(); }
      function areaRow(i, q) {
        var a = A[i], pg = h('div', { class: 'pg' + (a.lined ? '' : ' nocalc') }), body = h('div', { class: 'pgb' });
        var hits = q ? a.ids.filter(function (x) { return text(x).indexOf(q) >= 0; }) : null;
        if (q && !hits.length && (a.n + ' ' + a.says).toLowerCase().indexOf(q) < 0) return null;
        function show() {
          var on = open[i] || (q && hits.length);
          pg.classList.toggle('open', !!on);
          row.setAttribute('aria-expanded', on ? 'true' : 'false');
          body.textContent = '';
          if (!on) return;
          if ((to[i] || []).length) add(body, h('p', { class: 'hand quiet' }, 'Hands data to ', to[i].slice(0, 6).map(function (x, k) {
            return [k ? ', ' : '', h('b', { text: A[x[1]].n, title: 'through ' + x[3].join(', ') })];
          })));
          a.parts.forEach(function (p) {
            var ids = q ? p.e.filter(function (x) { return hits.indexOf(x) >= 0; }) : p.e;
            if (!ids.length) return;
            ids = ids.slice().sort(function (x, y) { return !(D.lines[x] && D.lines[x][1]) - !(D.lines[y] && D.lines[y][1]) || !!idle[x] - !!idle[y]; });
            if (a.parts.length > 1) add(body, h('h4', { class: 'part' }, p.n || 'Rest', h('small', { text: ' ' + plural(ids.length, 'entry point') })));
            add(body, fan(ids.map(function (x) { return h('div', {}, entryRow(x, D, idle)); }), 12, 'more'));
          });
        }
        var kinds = Object.keys(a.k).map(function (k) { return a.k[k] + ' ' + k; }).join(' · ');
        var row = h('button', { class: 'pgr', type: 'button', onclick: function () { if (open[i]) delete open[i]; else open[i] = 1; show(); keep(); } },
          h('span', { class: 'car', text: '▸' }), h('b', { class: 'pgn', text: a.n }),
          h('span', { class: 'pgrt' + (a.says ? ' says' : ''), title: a.says || null }, a.says || h('span', { class: 'quiet', text: kinds })),
          h('span', { class: 'pgc' }, h('b', { text: num(a.ids.length) }), ' entry points'),
          h('span', { class: 'pgm quiet', title: a.wr.length ? 'writes ' + a.wr.join(', ') : null }, a.tool ? 'not read' : num(a.lined) + ' with a line' + (a.wr.length ? ' · writes ' + a.wr.slice(0, 2).join(', ') : '')));
        add(pg, [h('div', { class: 'pgh' }, row), body]);
        show();
        return pg;
      }
      function fill(q) {
        list.textContent = '';
        order.forEach(function (k) {
          var rows = secs[k].map(function (i) { return areaRow(i, q); }).filter(Boolean);
          if (!rows.length) return;
          add(list, h('div', { class: 'sheet l1sec' }, h('h3', {}, k === 'tool' ? 'Build, test and ship' : (repoName(+k) || IX.title),
            h('small', { text: plural(secs[k].length, 'area') })), rows));
        });
        if (!list.firstChild) add(list, h('p', { class: 'empty', text: 'No area, entry point or line has those words.' }));
      }
      var tm = 0;
      inp.addEventListener('input', function () { clearTimeout(tm); tm = setTimeout(function () { fill(inp.value.trim().toLowerCase()); }, 120); });
      fill('');
      add(wrap, [inp, list]);
    });
  }
  // ---- routing, theme --------------------------------------------------------------------------------------------------
  function render() {
    var parts = (location.hash.slice(1) || 'areas').split('/'), v = parts[0];
    if (['areas', 'system', 'trace', 'logic'].indexOf(v) < 0) v = parts[0] = 'areas';
    document.querySelectorAll('#tabs a').forEach(function (a) { a.classList.toggle('on', a.getAttribute('data-v') === v); });
    var y = v === sysState.view ? window.scrollY : 0;
    sysState.view = v;
    var p = (v === 'areas' ? areasView : v === 'system' ? systemView : v === 'trace' ? traceView : logicView)(parts);
    Promise.resolve(p).then(function () { window.scrollTo(0, y); document.documentElement.setAttribute('data-ready', '1'); },
      function (e) { main.textContent = ''; main.appendChild(h('p', { class: 'wait', text: 'Could not load: ' + e.message })); });
  }
  function theme() {
    var want = (/[?&]theme=(dark|light)/.exec(location.search) || [])[1], saved = null;
    try { saved = localStorage.getItem('am-theme'); } catch (e) { /* storage may be off for local files */ }
    document.documentElement.setAttribute('data-theme', want || saved || 'light');
    document.getElementById('theme').addEventListener('click', function () {
      var t = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', t);
      try { localStorage.setItem('am-theme', t); } catch (e) { /* not kept */ }
    });
  }
  theme();
  var t0 = performance.now();
  Promise.all([load('index'), load('names')]).then(function (r) {
    IX = r[0]; N = r[1].t;
    document.getElementById('title').textContent = IX.title;
    document.title = 'Architecture · ' + IX.title;
    wireSearch();
    window.addEventListener('hashchange', render);
    render();
    document.documentElement.setAttribute('data-load-ms', Math.round(performance.now() - t0));
  }, function (e) { main.textContent = ''; main.appendChild(h('p', { class: 'wait', text: 'No map data beside this page (' + e.message + '). Run `codecop arch view` again.' })); });
})();
