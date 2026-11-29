'use strict';

/* ---------- DOM helpers: server strings always go in as text, never as HTML ---------- */

const $ = (id) => document.getElementById(id);
const SVG_NS = 'http://www.w3.org/2000/svg';

function build(node, attrs, children) {
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'text') node.textContent = v;
    else if (k === 'style') Object.assign(node.style, v);
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false || c === '') continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}
const el = (tag, attrs, ...children) => build(document.createElement(tag), attrs, children);
const svg = (tag, attrs, ...children) => build(document.createElementNS(SVG_NS, tag), attrs, children);
function mount(target, ...children) {
  const node = typeof target === 'string' ? $(target) : target;
  node.replaceChildren();
  return build(node, null, children);
}

/* ---------- Formatting ---------- */

const MINUS = '−';
const sign = (n) => (n > 0 ? '+' : n < 0 ? MINUS : '');
const digits = (n, d) => Math.abs(n).toLocaleString('en-US', {minimumFractionDigits: d, maximumFractionDigits: d});
const usd = (n, d = 2) => (n == null ? '—' : (n < 0 ? MINUS : '') + '$' + digits(n, d));
const signedUsd = (n, d = 2) => (n == null ? '—' : sign(Number(n.toFixed(d))) + '$' + digits(n, d));
const pct = (n, d = 1) => (n == null ? '—' : sign(Number(n.toFixed(d))) + digits(n, d) + '%');
const dir = (n) => (n > 0 ? 'up' : n < 0 ? 'down' : '');
const last = (arr) => (arr && arr.length ? arr[arr.length - 1] : null);

const parseDay = (s) => new Date(s.length === 10 ? s + 'T00:00:00' : s);   // date-only = local midnight
function fmtDay(s, extra = {}) {
  const d = parseDay(s);
  return isNaN(d) ? s : d.toLocaleDateString('en-US', {month: 'short', day: 'numeric', ...extra});
}
const fmtWhen = (s) => parseDay(s).toLocaleString('en-US',
  {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});
const fmtClock = (s) => parseDay(s).toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit', hour12: false});
const fmtET = (s) => new Date(s).toLocaleString('en-US',
  {timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', minute: '2-digit'}) + ' ET';
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/* ---------- Shared pieces ---------- */

const ICONS = {good: '✓', warning: '!', critical: '✕', info: 'i'};
const icon = (level) => el('span', {class: `sicon s-${level}`, 'aria-hidden': 'true', text: ICONS[level]});
const code = (t) => el('code', {text: t});
const numCell = (text) => el('td', {class: 'num', text: String(text)});
const levelFor = (used) => (used >= 0.8 ? 'critical' : used >= 0.5 ? 'warning' : 'good');

function meter(used, label) {
  const r = Math.max(0, Math.min(1, used || 0));
  const level = r >= 0.8 ? ' meter-critical' : r >= 0.5 ? ' meter-warning' : '';
  return el('div', {class: 'meter', role: 'meter', 'aria-label': label, 'aria-valuemin': 0,
                    'aria-valuemax': 100, 'aria-valuenow': Math.round(r * 100)},
    el('div', {class: 'meter-fill' + level, style: {width: `${r * 100}%`}}));
}

function thead(cols, numeric) {
  return el('thead', null, el('tr', null,
    cols.map((c, i) => el('th', {class: numeric.has(i) ? 'num' : null}, c))));
}

/* ---------- State and loading ---------- */

const state = {overview: null, signals: null, equityTable: false, openRuns: null};

async function getJSON(url) {
  const res = await fetch(url, {headers: {Accept: 'application/json'}});
  let body = {};
  try { body = await res.json(); } catch { /* not JSON */ }
  if (!res.ok || body.error) throw new Error(body.error || `HTTP ${res.status}`);
  return body;
}

async function loadOverview() {
  document.body.classList.add('refreshing');
  try {
    state.overview = await getJSON('/api/overview');
    renderOverview();
    $('updated').textContent = 'Updated ' +
      new Date().toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  } catch (e) {
    $('updated').textContent = 'Could not load: ' + e.message;
  } finally {
    document.body.classList.remove('refreshing');
  }
}

async function loadSignals() {
  try {
    state.signals = await getJSON('/api/signals');
    renderSignals();
  } catch (e) {
    if (!state.signals) mount('signals', el('p', {class: 'empty', text: 'Could not load signals: ' + e.message}));
  }
}

function section(id, fn) {
  try {
    fn();
  } catch (e) {
    console.error(e);
    mount(id, el('p', {class: 'empty', text: 'Could not show this section: ' + e.message}));
  }
}

function renderOverview() {
  const d = state.overview;
  section('market', () => renderHeader(d));
  section('alerts', () => renderAlerts(d));
  section('tile-value', () => renderTiles(d));
  section('equity-chart', () => renderEquity(d.equity));
  section('safety', () => renderSafety(d));
  section('positions', () => renderPositions(d));
  section('trades', () => renderTrades(d.trades));
  section('runs', () => renderRuns(d.runs));
  if (state.signals) section('signals', renderSignals);   // "held" tags follow positions
}

/* ---------- Header and alerts ---------- */

function renderHeader(d) {
  const mode = $('mode');
  mode.textContent = d.mode === 'live' ? 'LIVE' : 'PAPER';
  mode.className = 'pill' + (d.mode === 'live' ? ' pill-live' : '');
  const m = d.market;
  mount('market', el('span', {class: 'dot' + (m.open ? ' dot-open' : ''), 'aria-hidden': 'true'}),
    m.open ? `Market open · closes ${fmtET(m.next_close)}` : `Market closed · opens ${fmtET(m.next_open)}`);
  $('run-btn').textContent = d.mode === 'live' ? 'Run now (live)' : 'Run now';
}

function alertBox(level, title, ...detail) {
  return el('div', {class: `alert alert-${level}`, role: level === 'critical' ? 'alert' : 'status'},
    icon(level), el('div', null, el('strong', {text: title}), detail.length ? ' ' : null, detail));
}

function renderAlerts(d) {
  const r = d.risk, s = d.schedule, out = [];
  if (r.halted) {
    out.push(alertBox('critical', 'Trading is halted: no new buys.',
      `Stops and exits still run. Reason: ${r.halted}. To clear it, run `, code('python trader.py --resume')));
  }
  if (r.unprotected.length) {
    out.push(alertBox('critical', `No trailing stop on ${r.unprotected.join(', ')}.`,
      'The next run places one. Run the bot now to fix it sooner.'));
  }
  if (s.missed_days.length) {
    out.push(alertBox('warning', `The bot didn't run on ${plural(s.missed_days.length, 'trading day')}:`,
      s.missed_days.map((x) => fmtDay(x)).join(', ') + '.'));
  }
  if (!s.installed) {
    out.push(alertBox('warning', "The daily schedule isn't installed.",
      'Run ', code('./install_schedule.sh'), ' so the bot runs every weekday.'));
  }
  mount('alerts', out);
}

/* ---------- Stat tiles ---------- */

function tile(id, label, value, ...sub) {
  mount(id, el('div', {class: 'tile-label', text: label}), el('div', {class: 'tile-value', text: value}),
    sub.length ? el('div', {class: 'tile-sub'}, sub) : null);
}

function renderTiles(d) {
  const a = d.account, eq = d.equity, dd = d.risk.drawdown, al = d.allocation;

  tile('tile-value', 'Portfolio value', usd(a.portfolio_value),
    el('span', {class: dir(a.today_change), text: `${signedUsd(a.today_change)} (${pct(a.today_change_pct, 2)}) today`}),
    el('span', {text: `${signedUsd(a.total_pnl)} (${pct(a.total_pnl_pct, 2)}) vs ${usd(a.starting_capital, 0)} start`}));

  const bot = last(eq.portfolio), spy = last(eq.benchmark);
  if (!bot) {
    tile('tile-return', 'Return vs SPY', '—', 'No snapshots yet');
  } else {
    const gap = spy ? bot.return_pct - spy.return_pct : null;
    tile('tile-return', `Bot return since ${fmtDay(eq.start)}`, pct(bot.return_pct, 1),
      spy ? el('span', {text: `SPY ${pct(spy.return_pct, 1)} over the same period`})
          : el('span', {class: 'muted', text: 'SPY data unavailable'}),
      gap == null ? null : el('span', {class: dir(gap),
        text: `${Math.abs(gap).toFixed(1)} points ${gap >= 0 ? 'ahead of' : 'behind'} SPY`}));
  }

  const used = dd.limit_pct ? Math.max(0, -dd.pct) / dd.limit_pct : 0;
  tile('tile-drawdown', 'Drawdown from peak', pct(dd.pct, 1),
    dd.limit_pct ? meter(used, 'Share of the drawdown limit used') : null,
    el('span', {text: (dd.limit_pct ? `Auto-halt at ${MINUS}${dd.limit_pct}% · ` : '') + `peak ${usd(dd.peak, 0)}`}));

  const parts = [
    {name: 'In trades', value: al.invested, color: 'var(--series-1)'},
    {name: d.idle_ticker ? `T-bills (${d.idle_ticker})` : 'Idle fund', value: al.parked, color: 'var(--series-2)'},
    {name: 'Cash', value: al.cash, color: 'var(--series-3)'},
  ];
  const total = parts.reduce((t, p) => t + Math.max(0, p.value || 0), 0);
  const share = (v) => (total > 0 ? Math.max(0, v || 0) / total * 100 : 0);
  mount('tile-allocation',
    el('div', {class: 'tile-label', text: 'Where the money is'}),
    el('div', {class: 'tile-value', text: `${Math.round(share(al.invested))}% invested`}),
    el('div', {class: 'segbar', role: 'img',
               'aria-label': parts.map((p) => `${p.name} ${Math.round(share(p.value))}%`).join(', ')},
      parts.filter((p) => share(p.value) > 0)
           .map((p) => el('span', {style: {flex: `${share(p.value)} 1 0`, background: p.color}}))),
    el('div', {class: 'seg-legend'}, parts.map((p) => el('div', null,
      el('span', {class: 'swatch', style: {background: p.color}}),
      el('span', {text: p.name}),
      el('span', {class: 'amt', text: `${usd(p.value, 0)} · ${Math.round(share(p.value))}%`})))));
}

/* ---------- Return vs SPY chart ---------- */

function equitySeries(eq) {
  return [
    {label: 'Bot portfolio', short: 'Bot', color: 'var(--series-1)',
     points: eq.portfolio.map((p) => ({t: +parseDay(p.date), v: p.return_pct, value: p.value}))},
    {label: 'SPY (buy and hold)', short: 'SPY', color: 'var(--benchmark)',
     points: eq.benchmark.map((p) => ({t: +parseDay(p.date), v: p.return_pct}))},
  ].filter((s) => s.points.length);
}

function niceTicks(lo, hi, count = 4) {
  const span = hi - lo || 1;
  const mag = Math.pow(10, Math.floor(Math.log10(span / count)));
  const step = [1, 2, 2.5, 5, 10].map((k) => k * mag).find((s) => span / s <= count);
  const ticks = [];
  for (let v = Math.floor(lo / step) * step; v <= Math.ceil(hi / step) * step + step / 2; v += step) {
    ticks.push(Math.round(v * 1e6) / 1e6);
  }
  return ticks;
}

function timeTicks(t0, t1) {
  const spanDays = (t1 - t0) / 864e5, ticks = [];
  const d = new Date(t0);
  d.setHours(0, 0, 0, 0);
  if (spanDays > 75) {
    d.setDate(1);
    d.setMonth(d.getMonth() + 1);
    const step = spanDays > 400 ? 3 : 1;
    for (; +d <= t1; d.setMonth(d.getMonth() + step)) {
      ticks.push({t: +d, label: d.toLocaleDateString('en-US', d.getMonth() === 0 ? {month: 'short', year: 'numeric'} : {month: 'short'})});
    }
  } else {
    while (d.getDay() !== 1) d.setDate(d.getDate() + 1);   // Mondays
    for (; +d <= t1; d.setDate(d.getDate() + (spanDays > 30 ? 14 : 7))) {
      ticks.push({t: +d, label: d.toLocaleDateString('en-US', {month: 'short', day: 'numeric'})});
    }
  }
  return ticks;
}

function renderEquity(eq) {
  const note = $('equity-note');
  note.hidden = !eq.benchmark_error;
  note.textContent = eq.benchmark_error ? `SPY comparison unavailable: ${eq.benchmark_error}` : '';
  const table = state.equityTable;
  $('equity-table').hidden = !table;
  $('equity-chart').hidden = table;
  $('equity-legend').hidden = table;

  if (!eq.portfolio.length) {
    $('equity-sub').textContent = '';
    mount('equity-legend');
    mount('equity-table');
    mount('equity-chart', el('p', {class: 'empty', text: 'No snapshots yet. Each run records one in portfolio_history.csv.'}));
    $('equity-chart').hidden = false;
    return;
  }
  $('equity-sub').textContent = `Since the first recorded run on ${fmtDay(eq.start, {year: 'numeric'})}. ` +
    `The bot is recorded at each run (latest ${fmtDay(last(eq.portfolio).date)}); SPY at its last close before each run.`;
  const series = equitySeries(eq);
  mount('equity-legend', series.map((s) => el('span', null, el('i', {class: 'key', style: {background: s.color}}), s.label)));
  renderEquityTable(eq);
  if (!table) drawEquity(series);
}

function drawEquity(series) {
  const host = $('equity-chart');
  const W = Math.max(280, Math.round(host.clientWidth || 640));
  const H = W < 560 ? 240 : 360;
  const m = {top: 10, right: 84, bottom: 26, left: 46};
  const all = series.flatMap((s) => s.points);
  const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t));
  const ticksY = niceTicks(Math.min(0, ...all.map((p) => p.v)), Math.max(0, ...all.map((p) => p.v)));
  const yLo = ticksY[0], yHi = last(ticksY);
  const x = (t) => m.left + (t1 === t0 ? 0.5 : (t - t0) / (t1 - t0)) * (W - m.left - m.right);
  const y = (v) => m.top + (yHi - v) / (yHi - yLo || 1) * (H - m.top - m.bottom);

  const ends = series.map((s) => ({s, p: last(s.points)}));
  const summary = ends.map(({s, p}) => `${s.label} ${pct(p.v, 1)}`).join(', ');
  const root = svg('svg', {viewBox: `0 0 ${W} ${H}`, width: W, height: H, tabindex: 0, role: 'img',
    'aria-label': `Return since the first run: ${summary}. Use the arrow keys to read each day.`});

  for (const v of ticksY) {
    root.append(svg('line', {x1: m.left, x2: W - m.right, y1: y(v), y2: y(v), 'shape-rendering': 'crispEdges',
      style: {stroke: v === 0 ? 'var(--axis)' : 'var(--grid)', strokeWidth: 1}}));
    root.append(svg('text', {x: m.left - 8, y: y(v) + 4, 'text-anchor': 'end', text: `${sign(v)}${Math.abs(v)}%`}));
  }
  for (const tick of timeTicks(t0, t1)) {
    root.append(svg('text', {x: x(tick.t), y: H - 6, 'text-anchor': 'middle', text: tick.label}));
  }
  for (const s of [...series].reverse()) {   // the bot draws last, on top
    const d = s.points.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join('');
    root.append(svg('path', {d, style: {fill: 'none', stroke: s.color, strokeWidth: 2,
                                        strokeLinejoin: 'round', strokeLinecap: 'round'}}));
  }
  // End dots, and end labels unless they would collide (the legend carries identity then)
  const collide = ends.length === 2 && Math.abs(y(ends[0].p.v) - y(ends[1].p.v)) < 14;
  for (const {s, p} of ends) {
    root.append(svg('circle', {cx: x(p.t), cy: y(p.v), r: 4,
      style: {fill: s.color, stroke: 'var(--surface)', strokeWidth: 2}}));
    if (!collide) {
      root.append(svg('text', {class: 'end-label', x: x(p.t) + 9, y: y(p.v) + 4, text: `${s.short} ${pct(p.v, 1)}`}));
    }
  }

  // Hover / keyboard layer: a crosshair that snaps to the nearest day
  const dates = [...new Set(all.map((p) => p.t))].sort((a, b) => a - b);
  const lookup = series.map((s) => new Map(s.points.map((p) => [p.t, p])));
  const cross = svg('line', {y1: m.top, y2: H - m.bottom, style: {stroke: 'var(--axis)', strokeWidth: 1, visibility: 'hidden'}});
  const dots = series.map((s) => svg('circle', {r: 4, style: {fill: s.color, stroke: 'var(--surface)', strokeWidth: 2, visibility: 'hidden'}}));
  const hit = svg('rect', {x: m.left, y: m.top, width: W - m.left - m.right, height: H - m.top - m.bottom,
                           style: {fill: 'transparent', cursor: 'crosshair'}});
  root.append(cross, ...dots, hit);

  let idx = null;
  const tip = $('tooltip');
  function show(i, clientX, clientY) {
    idx = Math.max(0, Math.min(dates.length - 1, i));
    const t = dates[idx], cx = x(t);
    cross.setAttribute('x1', cx);
    cross.setAttribute('x2', cx);
    cross.style.visibility = 'visible';
    const rows = series.map((s, k) => {
      const p = lookup[k].get(t);
      dots[k].style.visibility = p ? 'visible' : 'hidden';
      if (p) { dots[k].setAttribute('cx', cx); dots[k].setAttribute('cy', y(p.v)); }
      const name = !p ? `${s.short} · no run that day` : p.value != null ? `${s.short} · ${usd(p.value, 0)}` : s.short;
      return el('div', {class: 'tt-row'}, el('i', {class: 'key', style: {background: s.color}}),
        el('strong', {text: p ? pct(p.v, 2) : '—'}), el('span', {class: 'tt-name', text: name}));
    });
    mount(tip, el('div', {class: 'tt-date', text: new Date(t).toLocaleDateString('en-US',
      {weekday: 'short', month: 'short', day: 'numeric', year: 'numeric'})}), rows);
    tip.hidden = false;
    const box = root.getBoundingClientRect(), scale = box.width / W;
    const px = clientX ?? box.left + cx * scale, py = clientY ?? box.top + (m.top + 40) * scale;
    let left = px + 14;
    if (left + tip.offsetWidth > window.innerWidth - 8) left = px - tip.offsetWidth - 14;
    const top = Math.max(8, Math.min(window.innerHeight - tip.offsetHeight - 8, py - tip.offsetHeight / 2));
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }
  function hide() {
    idx = null;
    cross.style.visibility = 'hidden';
    dots.forEach((dot) => { dot.style.visibility = 'hidden'; });
    tip.hidden = true;
  }
  function nearest(clientX) {
    const box = root.getBoundingClientRect();
    const sx = (clientX - box.left) * (W / box.width);
    const t = t0 + (sx - m.left) / (W - m.left - m.right) * (t1 - t0);
    let best = 0;
    for (let i = 1; i < dates.length; i++) if (Math.abs(dates[i] - t) < Math.abs(dates[best] - t)) best = i;
    return best;
  }
  hit.addEventListener('pointermove', (e) => show(nearest(e.clientX), e.clientX, e.clientY));
  hit.addEventListener('pointerleave', hide);
  root.addEventListener('focus', () => show(dates.length - 1));
  root.addEventListener('blur', hide);
  root.addEventListener('keydown', (e) => {
    const moves = {ArrowLeft: -1, ArrowRight: 1};
    if (e.key in moves) show((idx ?? dates.length - 1) + moves[e.key]);
    else if (e.key === 'Home') show(0);
    else if (e.key === 'End') show(dates.length - 1);
    else if (e.key === 'Escape') hide();
    else return;
    e.preventDefault();
  });
  mount(host, root);
}

function renderEquityTable(eq) {
  const spy = new Map(eq.benchmark.map((p) => [p.date, p.return_pct]));
  const rows = [...eq.portfolio].reverse().map((p) => el('tr', null,
    el('td', {text: fmtDay(p.date, {year: 'numeric'})}),
    numCell(usd(p.value)), numCell(pct(p.return_pct, 2)),
    numCell(spy.has(p.date) ? pct(spy.get(p.date), 2) : '—')));
  mount('equity-table', el('table', null,
    thead(['Run date', 'Portfolio', 'Bot return', 'SPY return'], new Set([1, 2, 3])),
    el('tbody', null, rows)));
}

/* ---------- Safety and schedule ---------- */

function srow(level, title, detail, extra) {
  return el('div', {class: 'srow'}, icon(level), el('div', null,
    el('div', {class: 'srow-title', text: title}),
    detail ? el('div', {class: 'srow-detail'}, detail) : null, extra));
}

function renderSafety(d) {
  const r = d.risk, s = d.schedule, rows = [];
  rows.push(r.halted ? srow('critical', 'Halted: no new buys', `Reason: ${r.halted}`)
                     : srow('good', 'Trading active', 'Buys allowed. Stops and exits always run.'));

  const day = r.daily;
  if (day.change_pct != null && day.limit_pct) {
    const used = Math.max(0, -day.change_pct) / day.limit_pct;
    rows.push(srow(levelFor(used), `${pct(day.change_pct, 2)} since the last run`,
      `Daily loss limit ${MINUS}${day.limit_pct}% · last run ${fmtDay(day.since)}`,
      meter(used, 'Share of the daily loss limit used')));
  }
  const dd = r.drawdown;
  if (dd.limit_pct) {
    const used = Math.max(0, -dd.pct) / dd.limit_pct;
    rows.push(srow(levelFor(used), `${pct(dd.pct, 1)} from peak`,
      `Drawdown limit ${MINUS}${dd.limit_pct}%` + (dd.peak_since ? ` · peak measured since ${fmtDay(dd.peak_since)}` : ''),
      meter(used, 'Share of the drawdown limit used')));
  }

  const groups = r.groups.map((g) => `${g.name.replace(/_/g, ' ')} ${g.held} of ${g.max}`).join(' · ');
  rows.push(srow('info', `${r.slots.held} of ${r.slots.max} position slots used`, groups ? `Group cap: ${groups}` : null));

  const held = d.positions.filter((p) => !p.idle).length;
  rows.push(r.unprotected.length
    ? srow('critical', `No stop on ${r.unprotected.join(', ')}`, 'The next run places one.')
    : srow('good', held ? 'Every position has a stop at Alpaca' : 'No positions need stops',
           held ? 'Enforced by the broker, even with the laptop off.' : null));

  const run = d.runs[0];
  if (run) {
    const bad = ['crashed', 'refused to run', 'did not finish'].includes(run.status);
    const counts = [run.errors && plural(run.errors, 'error'), run.warnings && plural(run.warnings, 'warning')]
      .filter(Boolean).join(', ');
    rows.push(srow(bad ? 'critical' : run.errors ? 'warning' : 'good', `Last run ${fmtWhen(run.start)}`,
      run.status + (counts ? ` · ${counts}` : '')));
  } else {
    rows.push(srow('warning', 'No runs in the log yet'));
  }
  if (s.missed_days.length) {
    rows.push(srow('warning', `Missed ${plural(s.missed_days.length, 'trading day')}`,
      s.missed_days.map((x) => fmtDay(x)).join(', ')));
  }
  rows.push(s.installed
    ? srow('good', `Next run ${fmtWhen(s.next_run)}`, s.source === 'docker'
        ? 'Scheduled by the Docker scheduler on the server.'
        : 'Scheduled with launchd. Catches up after sleep.')
    : srow('warning', 'Schedule not installed', ['Run ', code('./install_schedule.sh'), ' or deploy with Docker.']));
  rows.push(r.heartbeat
    ? srow('good', 'Heartbeat monitor on', 'You get an alert if a run never happens.')
    : srow('warning', 'Heartbeat monitor off', ['Add ', code('HEALTHCHECK_URL'), ' to .env (see the README).']));
  rows.push(r.discord ? srow('good', 'Discord alerts on')
                      : srow('info', 'Discord alerts off', ['Add ', code('DISCORD_WEBHOOK_URL'), ' to .env.']));
  rows.push(r.earnings_blackout_days
    ? srow('info', `Earnings blackout: ${r.earnings_blackout_days} trading days`, 'No new positions right before a report.')
    : srow('info', 'Earnings filter off'));
  mount('safety', rows);
}

/* ---------- Positions ---------- */

function renderPositions(d) {
  const bot = d.positions.filter((p) => !p.idle), idle = d.positions.filter((p) => p.idle);
  $('positions-sub').textContent = `${bot.length} open · ${usd(d.allocation.invested, 0)} in trades` +
    (idle.length ? ` · ${usd(d.allocation.parked, 0)} parked in ${idle.map((p) => p.symbol).join(', ')}` : '');
  const cols = ['Symbol', 'Shares', 'Entry', 'Price', 'Value', 'Weight', 'Unrealized P&L', 'Trailing stop', 'Room to stop'];
  const pnl = (p, d) => el('td', {class: 'num'},
    el('span', {class: dir(p.pnl), text: `${signedUsd(p.pnl)} (${pct(p.pnl_pct, d)})`}));
  const weight = (p) => numCell(p.weight_pct != null ? `${p.weight_pct.toFixed(1)}%` : '—');

  const rows = bot.map((p) => el('tr', null,
    el('td', null, el('span', {class: 'ticker', text: p.symbol})),
    numCell(p.qty), numCell(usd(p.entry)), numCell(usd(p.price)), numCell(usd(p.value, 0)), weight(p), pnl(p, 1),
    el('td', {class: 'num'}, p.stop != null ? usd(p.stop)
      : el('span', {class: 'check'}, icon('critical'), 'not set')),
    numCell(p.room_to_stop_pct != null ? `${p.room_to_stop_pct.toFixed(1)}% away` : '—')));
  if (!bot.length) {
    rows.push(el('tr', null, el('td', {colspan: cols.length, class: 'empty',
      text: 'No open trades. Cash waits in T-bills until a buy signal fires.'})));
  }
  for (const p of idle) {
    rows.push(el('tr', {class: 'row-idle'},
      el('td', null, el('span', {class: 'ticker', text: p.symbol}), el('span', {class: 'tag', text: 'idle cash'})),
      numCell(p.qty), numCell(usd(p.entry)), numCell(usd(p.price)), numCell(usd(p.value, 0)), weight(p), pnl(p, 2),
      numCell('not needed'), numCell('—')));
  }
  mount('positions', el('table', null, thead(cols, new Set([1, 2, 3, 4, 5, 6, 7, 8])), el('tbody', null, rows)));
}

/* ---------- Watchlist ---------- */

function sparkline(values, ticker) {
  const pts = values.map((v, i) => [i, v]).filter(([, v]) => v != null);
  if (pts.length < 2) return '—';
  const W = 96, H = 28, pad = 4;
  const vs = pts.map(([, v]) => v), lo = Math.min(...vs), hi = Math.max(...vs);
  const x = (i) => pad + i / (values.length - 1) * (W - 2 * pad);
  const y = (v) => pad + (hi - v) / (hi - lo || 1) * (H - 2 * pad);
  const d = pts.map(([i, v], k) => `${k ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join('');
  const [li, lv] = last(pts);
  const label = `${ticker}, last ${values.length} trading days: ${pct((lv / pts[0][1] - 1) * 100, 1)}`;
  return svg('svg', {class: 'spark', width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': label},
    svg('title', {text: label}),
    svg('path', {d, style: {fill: 'none', stroke: 'var(--muted)', strokeWidth: 1.5, strokeLinejoin: 'round', strokeLinecap: 'round'}}),
    svg('circle', {cx: x(li), cy: y(lv), r: 3, style: {fill: 'var(--series-1)'}}));
}

function rsiCell(rsi, rules) {
  if (rsi == null) return '—';
  const W = 64, H = 14, xr = (v) => 3 + Math.max(0, Math.min(100, v)) / 100 * (W - 6);
  return el('span', {class: 'rsi'}, el('b', {text: rsi.toFixed(0)}),
    svg('svg', {width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true'},
      svg('line', {x1: 3, x2: W - 3, y1: H / 2, y2: H / 2, style: {stroke: 'var(--grid)', strokeWidth: 4, strokeLinecap: 'round'}}),
      [rules.rsi_oversold, rules.rsi_overbought].map((v) => svg('line',
        {x1: xr(v), x2: xr(v), y1: 1, y2: H - 1, style: {stroke: 'var(--axis)', strokeWidth: 1}})),
      svg('circle', {cx: xr(rsi), cy: H / 2, r: 4, style: {fill: 'var(--ink-2)', stroke: 'var(--surface)', strokeWidth: 2}})));
}

function check(met, text) {
  return el('span', {class: 'check' + (met ? ' check-yes' : '')},
    el('span', {class: 'check-icon', 'aria-hidden': 'true', text: met ? '✓' : '✕'}),
    el('span', {class: 'visually-hidden', text: met ? 'Yes: ' : 'No: '}), text);
}

const TREND_LABELS = {'golden cross': 'Golden cross', 'death cross': 'Death cross', uptrend: 'Uptrend', downtrend: 'Downtrend'};

function earningsCell(e) {
  if (e.error) return el('span', {class: 'muted', text: 'unavailable'});
  if (!e.date) return el('span', {class: 'muted', text: '—'});
  return el('span', null, fmtDay(e.date), e.blackout ? el('span', {class: 'tag tag-warning', text: 'blackout'}) : null);
}

function explain(r, held) {
  if (r.signal === 'none') return '';
  const why = r.reasons.join(' | ');
  if (r.signal === 'sell') {
    return held.has(r.ticker) ? `Sell signal: ${why}. The next run exits this position.`
                              : `Sell signal: ${why}. Not held, so there is nothing to sell.`;
  }
  if (held.has(r.ticker)) return `Buy signal: ${why}. Already held.`;
  if (r.earnings.blackout) return `Buy signal: ${why}. Skipped: earnings on ${fmtDay(r.earnings.date)}.`;
  return `Buy signal: ${why}. The next run buys it if a slot, the group cap and cash allow.`;
}

function renderSignals() {
  const sig = state.signals, rules = sig.rules;
  const held = new Set((state.overview ? state.overview.positions : []).filter((p) => !p.idle).map((p) => p.symbol));
  $('signals-sub').textContent = `How close each ticker is to a buy, using the ${sig.bar_date ? fmtDay(sig.bar_date) : 'latest'} close. ` +
    'The RSI-dip buy needs all four checks; the other buy rule is a golden cross (see Trend).';
  const small = (t) => el('small', {text: t});
  const cols = ['Ticker', 'Price', '60 days', ['RSI', small(`buy < ${rules.rsi_oversold} · sell > ${rules.rsi_overbought}`)],
    ['Dipped', small(`RSI < ${rules.rsi_oversold} in ${rules.lookback}d`)], ['Uptrend', small('above 200-day')],
    ['Momentum', small('MACD turning up')], ['Volume', small('vs 20-day avg')], 'Checks', 'Trend', 'Earnings', 'Signal'];
  const rows = [];
  for (const r of sig.rows) {
    if (r.error) {
      rows.push(el('tr', null, el('td', null, el('span', {class: 'ticker', text: r.ticker})),
        el('td', {colspan: cols.length - 1, class: 'muted', text: `Data error: ${r.error}`})));
      continue;
    }
    const c = Object.fromEntries(r.conditions.map((x) => [x.key, x]));
    const note = explain(r, held);
    rows.push(el('tr', {class: note ? 'has-sub' : null},
      el('td', null, el('span', {class: 'ticker', text: r.ticker}), held.has(r.ticker) ? el('span', {class: 'tag', text: 'held'}) : null),
      el('td', {class: 'num'}, usd(r.price), el('div', {class: `small ${dir(r.change_pct)}`, text: pct(r.change_pct, 1)})),
      el('td', null, sparkline(r.spark, r.ticker)),
      el('td', null, rsiCell(r.rsi, rules)),
      el('td', null, check(c.rsi_dipped.met, c.rsi_dipped.value != null ? `low ${c.rsi_dipped.value.toFixed(0)}` : '')),
      el('td', null, check(c.above_sma200.met, pct(c.above_sma200.value, 1))),
      el('td', null, check(c.macd_turning_up.met, c.macd_turning_up.met ? 'rising' : 'falling')),
      el('td', null, check(c.high_volume.met, c.high_volume.value != null ? `${c.high_volume.value.toFixed(1)}×` : '—')),
      el('td', {class: 'num'}, el('span', {class: 'met' + (r.met === 4 ? ' met-4' : ''), text: `${r.met} of 4`})),
      el('td', null, TREND_LABELS[r.trend] || r.trend,
        el('div', {class: 'small muted', text: `50-day ${pct(r.trend_gap_pct, 1)} vs 200-day`})),
      el('td', null, earningsCell(r.earnings)),
      el('td', null, el('span', {class: `signal signal-${r.signal}`, text: r.signal === 'none' ? 'none' : r.signal.toUpperCase()}))));
    if (note) rows.push(el('tr', {class: 'sub-row'}, el('td'), el('td', {colspan: cols.length - 1, text: note})));
  }
  mount('signals', el('table', null, thead(cols, new Set([1, 8])), el('tbody', null, rows)));
}

/* ---------- Trades and runs ---------- */

function renderTrades(t) {
  const stats = [
    ['Trades', String(t.count)],
    ['Win rate', t.win_rate_pct != null ? `${t.win_rate_pct.toFixed(0)}%` : '—'],
    ['Realized P&L', t.count ? signedUsd(t.total_pnl, 0) : '—'],
    ['Profit factor', t.profit_factor != null ? t.profit_factor.toFixed(2) : '—'],
    ['Average hold', t.avg_hold_days != null ? `${t.avg_hold_days.toFixed(0)} days` : '—'],
  ];
  const head = el('div', {class: 'stats'}, stats.map(([k, v]) =>
    el('div', null, el('div', {class: 'stat-label', text: k}), el('div', {class: 'stat-value', text: v}))));
  if (!t.recent.length) {
    mount('trades', head, el('p', {class: 'empty', text: 'No completed trades yet. A trade shows up here once a position is sold.'}));
    return;
  }
  const rows = t.recent.map((x) => el('tr', null,
    el('td', null, el('span', {class: 'ticker', text: x.symbol})),
    el('td', {text: `${fmtDay(x.entry_date)} → ${fmtDay(x.exit_date)}`}),
    numCell(x.hold_days),
    el('td', {class: 'num'}, el('span', {class: dir(x.pnl_pct), text: pct(x.pnl_pct, 1)})),
    el('td', {class: 'num'}, el('span', {class: dir(x.pnl), text: signedUsd(x.pnl)}))));
  mount('trades', head, el('div', {class: 'table-wrap'}, el('table', null,
    thead(['Symbol', 'Held', 'Days', 'Return', 'P&L'], new Set([2, 3, 4])), el('tbody', null, rows))));
}

const TRADE_LINE = /BUY signal|SELL signal|Order placed|TRAILING STOP|stop placed|Selling|Buying/;
const LEVEL_TAGS = {ERROR: 'error', WARNING: 'warn', INFO: 'info'};

function renderRuns(runs) {
  if (!runs.length) {
    mount('runs', el('p', {class: 'empty', text: 'No runs logged yet.'}));
    return;
  }
  if (!state.openRuns) state.openRuns = new Set([runs[0].start]);
  mount('runs', runs.map((run) => {
    const bad = ['crashed', 'refused to run', 'did not finish'].includes(run.status);
    const level = bad ? 'critical' : run.errors ? 'warning' : run.status.startsWith('skipped') ? 'info' : 'good';
    const counts = [run.errors && plural(run.errors, 'error'), run.warnings && plural(run.warnings, 'warning')]
      .filter(Boolean).join(', ');
    const details = el('details', {class: 'run', open: state.openRuns.has(run.start)},
      el('summary', null, icon(level),
        el('span', null, el('span', {class: 'when', text: fmtWhen(run.start)}), el('span', {class: 'what', text: ` · ${run.status}`})),
        el('span', {class: 'what', text: counts})),
      run.lines.length
        ? el('div', {class: 'log'}, run.lines.map((l) => el('div', null,
            el('span', {class: 't', text: fmtClock(l.time)}),
            el('span', {class: `lv lv-${l.level}`, text: LEVEL_TAGS[l.level] || l.level.toLowerCase()}),
            el('span', {class: TRADE_LINE.test(l.msg) ? 'trade' : null, text: l.msg}))))
        : el('p', {class: 'sub', text: 'Nothing logged beyond the run header.'}));
    details.addEventListener('toggle', () => {
      if (details.open) state.openRuns.add(run.start);
      else state.openRuns.delete(run.start);
    });
    return details;
  }));
}

/* ---------- Run buttons ---------- */

async function runBot(dry) {
  const live = state.overview && state.overview.mode === 'live';
  if (!dry && !confirm(live ? 'LIVE MODE: this can place real orders with real money. Run the bot now?'
                            : 'Run the bot now? It can place orders in your paper account.')) return;
  const buttons = [$('preview-btn'), $('run-btn')];
  $('run-title').textContent = dry ? 'Preview run (dry run: no orders, nothing saved)' : 'Run';
  $('run-output').textContent = 'Running… this can take up to a minute.';
  if (!$('run-dialog').open) $('run-dialog').showModal();
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const res = await fetch('/api/run', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify({dry})});
    const body = await res.json().catch(() => ({}));
    const output = (body.output || '').trim() || '(no output)';
    $('run-output').textContent = (res.ok && body.ok !== false ? '' : 'The run ended with an error.\n\n') + output;
  } catch (e) {
    $('run-output').textContent = 'Could not start the run: ' + e.message;
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
    loadOverview();
    loadSignals();
  }
}

/* ---------- Wire up ---------- */

// ?theme=light or ?theme=dark overrides the system setting
const theme = new URLSearchParams(location.search).get('theme');
if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;

$('preview-btn').addEventListener('click', () => runBot(true));
$('run-btn').addEventListener('click', () => runBot(false));
$('run-close').addEventListener('click', () => $('run-dialog').close());
$('equity-table-btn').addEventListener('click', () => {
  state.equityTable = !state.equityTable;
  const btn = $('equity-table-btn');
  btn.setAttribute('aria-pressed', String(state.equityTable));
  btn.textContent = state.equityTable ? 'Chart' : 'Table';
  if (state.overview) renderEquity(state.overview.equity);
});
let resizeTimer;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (state.overview) renderEquity(state.overview.equity); }, 150);
});
window.addEventListener('scroll', () => { $('tooltip').hidden = true; }, {passive: true});

loadOverview();
loadSignals();
setInterval(loadOverview, 60 * 1000);
setInterval(loadSignals, 5 * 60 * 1000);
