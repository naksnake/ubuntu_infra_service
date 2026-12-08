// Monitoring / measurement visuals: status marks, meters and a single-series
// time chart. Plain SVG + DOM, no library. Rules followed throughout:
//   - a status is always an icon + a word, colour only reinforces it
//   - text is drawn in the text inks, never in a data colour
//   - one measure per chart, one axis per chart
//   - every charted value is also reachable as a table

const HEALTH = {
  ok:      { icon: '●', word: 'Healthy' },
  warn:    { icon: '▲', word: 'Warning' },
  crit:    { icon: '◆', word: 'Critical' },
  down:    { icon: '✕', word: 'Unreachable' },
  unknown: { icon: '○', word: 'No data' },
};

function healthMark(status, short) {
  const h = HEALTH[status] || HEALTH.unknown;
  return '<span class="hmark h-' + esc(status in HEALTH ? status : 'unknown') + '">' +
    '<span class="hicon" aria-hidden="true">' + h.icon + '</span>' +
    (short ? '<span class="sr">' + h.word + '</span>' : h.word) + '</span>';
}

// A ratio against its limit. `limits` = [warning at, critical at] or null for
// a measure where "high" is not a fault (CPU busy on a unit under test).
function meter(pct, limits, text) {
  if (pct == null) return '<span class="muted">—</span>';
  const lv = !limits ? 0 : pct >= limits[1] ? 2 : pct >= limits[0] ? 1 : 0;
  const w = Math.max(0, Math.min(100, pct));
  return '<span class="meterrow"><span class="meter lv' + lv + '"><span style="width:' + w.toFixed(1) +
    '%"></span></span><span class="meterval">' + esc(text != null ? text : Math.round(pct) + '%') +
    (lv ? ' <span class="hicon h-' + (lv === 2 ? 'crit' : 'warn') + '" aria-hidden="true">' +
      (lv === 2 ? '◆' : '▲') + '</span>' : '') + '</span></span>';
}

function fmtDuration(s) {
  if (s == null) return '—';
  s = Math.round(s);
  if (s < 90) return s + ' s';
  if (s < 5400) return Math.round(s / 60) + ' min';
  if (s < 172800) return Math.round(s / 3600) + ' h';
  return Math.round(s / 86400) + ' d';
}

function fmtMem(mb) {
  if (mb == null) return '—';
  if (mb >= 1024 * 1024) return (mb / 1024 / 1024).toFixed(1) + ' TB';
  if (mb >= 1024) return (mb / 1024).toFixed(mb >= 10240 ? 0 : 1) + ' GB';
  return Math.round(mb) + ' MB';
}

function _niceMax(v) {
  if (!(v > 0)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 2.5, 5, 10]) if (v <= m * p) return m * p;
  return 10 * p;
}

function _svg(tag, attrs, parent) {
  const n = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const k in attrs) n.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(n);
  return n;
}

function _hhmm(ts, withDay, withSec) {
  const d = new Date(ts * 1000), p = n => String(n).padStart(2, '0');
  return (withDay ? p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' : '') +
    p(d.getHours()) + ':' + p(d.getMinutes()) + (withSec ? ':' + p(d.getSeconds()) : '');
}

// lineChart(container, {points:[{t, v}], unit, max, title, digits})
// `v` null = no reading (unit unreachable): the line breaks there.
function lineChart(el, o) {
  const pts = o.points || [], unit = o.unit || '', digits = o.digits == null ? 0 : o.digits;
  const fmt = v => v.toFixed(digits) + (unit === '%' ? '%' : unit ? ' ' + unit : '');
  el.textContent = '';
  el.classList.add('chart');
  const head = document.createElement('div');
  head.className = 'chart-head';
  const title = document.createElement('b');
  title.textContent = o.title || '';
  head.appendChild(title);
  const have = pts.filter(p => p.v != null);
  const now = document.createElement('span');
  now.className = 'chart-now';
  now.textContent = have.length ? fmt(have[have.length - 1].v) : '';
  head.appendChild(now);
  el.appendChild(head);
  if (!have.length) {
    const e = document.createElement('div');
    e.className = 'empty';
    e.textContent = 'No readings in this period yet.';
    el.appendChild(e);
    return;
  }

  const W = Math.max(280, el.clientWidth || 480), H = 168;
  const L = 44, R = 14, T = 10, B = 24, pw = W - L - R, ph = H - T - B;
  const t0 = pts[0].t, t1 = Math.max(pts[pts.length - 1].t, t0 + 1);
  const ymax = o.max || _niceMax(Math.max(...have.map(p => p.v)) * 1.05);
  const X = t => L + (t - t0) / (t1 - t0) * pw, Y = v => T + ph - Math.min(v, ymax) / ymax * ph;
  const wrap = document.createElement('div');
  wrap.className = 'chart-plot';
  el.appendChild(wrap);
  const svg = _svg('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img', tabindex: 0,
    'aria-label': (o.title || 'chart') + ', latest ' + fmt(have[have.length - 1].v) }, wrap);

  for (let i = 0; i <= 2; i++) {             // hairline grid + y ticks
    const v = ymax * i / 2, y = Y(v);
    _svg('line', { x1: L, x2: W - R, y1: y, y2: y, class: i ? 'ch-grid' : 'ch-axis' }, svg);
    const t = _svg('text', { x: L - 8, y: y + 4, 'text-anchor': 'end', class: 'ch-tick' }, svg);
    t.textContent = (Number.isInteger(v) ? v : v.toFixed(ymax < 1 ? 2 : 1)) + (unit === '%' ? '%' : '');
  }
  const span = t1 - t0, n = W > 520 ? 5 : 3;
  for (let i = 0; i < n; i++) {              // x ticks
    const t = t0 + span * i / (n - 1);
    const tx = _svg('text', { x: X(t), y: H - 6, class: 'ch-tick',
      'text-anchor': i === 0 ? 'start' : i === n - 1 ? 'end' : 'middle' }, svg);
    tx.textContent = _hhmm(t, span > 86400, span < 600);   // a short period needs seconds to tell ticks apart
  }

  // one path per unbroken stretch of readings; a faint wash under each
  let seg = [];
  const flush = () => {
    if (!seg.length) return;
    const d = seg.map((p, i) => (i ? 'L' : 'M') + X(p.t).toFixed(1) + ' ' + Y(p.v).toFixed(1)).join('');
    _svg('path', { d: d + `L${X(seg[seg.length - 1].t).toFixed(1)} ${T + ph}L${X(seg[0].t).toFixed(1)} ${T + ph}Z`,
      class: 'ch-area' }, svg);
    _svg('path', { d, class: 'ch-line' }, svg);
    if (seg.length === 1) _svg('circle', { cx: X(seg[0].t), cy: Y(seg[0].v), r: 2, class: 'ch-dot' }, svg);
    seg = [];
  };
  pts.forEach(p => { if (p.v == null) flush(); else seg.push(p); });
  flush();
  const last = have[have.length - 1];
  _svg('circle', { cx: X(last.t), cy: Y(last.v), r: 4, class: 'ch-dot ch-ring' }, svg);

  // hover / keyboard: the crosshair finds the time, the tooltip gives the value
  const cross = _svg('line', { y1: T, y2: T + ph, class: 'ch-cross', visibility: 'hidden' }, svg);
  const mark = _svg('circle', { r: 4, class: 'ch-dot ch-ring', visibility: 'hidden' }, svg);
  const tip = document.createElement('div');
  tip.className = 'chart-tip';
  tip.hidden = true;
  const tv = document.createElement('b'), tt = document.createElement('span');
  tip.append(tv, tt);
  wrap.appendChild(tip);
  let idx = -1;
  const show = i => {
    idx = Math.max(0, Math.min(pts.length - 1, i));
    const p = pts[idx], x = X(p.t);
    cross.setAttribute('x1', x); cross.setAttribute('x2', x); cross.setAttribute('visibility', 'visible');
    if (p.v != null) {
      mark.setAttribute('cx', x); mark.setAttribute('cy', Y(p.v)); mark.setAttribute('visibility', 'visible');
    } else mark.setAttribute('visibility', 'hidden');
    tv.textContent = p.v != null ? fmt(p.v) : 'no reading';
    tt.textContent = _hhmm(p.t, true, true);
    tip.hidden = false;
    tip.style.left = Math.max(0, Math.min(W - 130, x + (x > W - 150 ? -128 : 10))) + 'px';
  };
  const hide = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); mark.setAttribute('visibility', 'hidden'); };
  svg.addEventListener('pointermove', e => {
    const t = t0 + (e.offsetX - L) / pw * (t1 - t0);
    let best = 0;
    for (let i = 1; i < pts.length; i++) if (Math.abs(pts[i].t - t) < Math.abs(pts[best].t - t)) best = i;
    show(best);
  });
  svg.addEventListener('pointerleave', hide);
  svg.addEventListener('focus', () => show(idx < 0 ? pts.length - 1 : idx));
  svg.addEventListener('blur', hide);
  svg.addEventListener('keydown', e => {
    if (e.key === 'ArrowLeft') { show(idx - 1); e.preventDefault(); }
    if (e.key === 'ArrowRight') { show(idx + 1); e.preventDefault(); }
  });

  // table twin of the chart
  const det = document.createElement('details');
  det.className = 'chart-table';
  const sum = document.createElement('summary');
  sum.textContent = 'Show as table';
  det.appendChild(sum);
  const box = document.createElement('div'), tbl = document.createElement('table');
  tbl.innerHTML = '<thead><tr><th>Time</th><th></th></tr></thead>';
  tbl.querySelector('th:last-child').textContent = (o.title || 'Value');
  const tb = document.createElement('tbody');
  for (let i = pts.length - 1; i >= 0; i--) {
    const tr = document.createElement('tr'), a = document.createElement('td'), b = document.createElement('td');
    a.textContent = _hhmm(pts[i].t, true, true);
    b.textContent = pts[i].v != null ? fmt(pts[i].v) : 'no reading';
    tr.append(a, b); tb.appendChild(tr);
  }
  tbl.appendChild(tb); box.appendChild(tbl); det.appendChild(box); el.appendChild(det);
}
