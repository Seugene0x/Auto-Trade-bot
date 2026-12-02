'use strict';
/* Shared by crypto.js and memecoins.js; load it first. */

/* ---------- DOM and formatting helpers (server strings go in as text, never HTML) ---------- */

const $ = (id) => document.getElementById(id);
function build(node, attrs, children) {
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'text') node.textContent = v;
    else if (k === 'style') Object.assign(node.style, v);
    else node.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false || c === '') continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}
const el = (tag, attrs, ...kids) => build(document.createElement(tag), attrs, kids);
const svg = (tag, attrs, ...kids) => build(document.createElementNS('http://www.w3.org/2000/svg', tag), attrs, kids);
const mount = (id, ...kids) => { const n = $(id); n.replaceChildren(); return build(n, null, kids); };

const MINUS = '−';
const sign = (n) => (n > 0 ? '+' : n < 0 ? MINUS : '');
const digitsFor = (n) => (Math.abs(n) >= 1000 ? 2 : Math.abs(n) >= 1 ? 4 : 6);
const price = (n) => (n == null ? '—' : '$' + Math.abs(n).toLocaleString('en-US',
  {minimumFractionDigits: Math.min(2, digitsFor(n)), maximumFractionDigits: digitsFor(n)}));
const usd = (n, d = 2) => (n == null ? '—' : (n < 0 ? MINUS : '') + '$' + Math.abs(n).toLocaleString('en-US',
  {minimumFractionDigits: d, maximumFractionDigits: d}));
const signedUsd = (n) => (n == null ? '—' : sign(Number(n.toFixed(2))) + usd(Math.abs(n)));
const pct = (n, d = 1) => (n == null ? '—' : sign(Number(n.toFixed(d))) + Math.abs(n).toFixed(d) + '%');
const dir = (n, d = 2) => {                     // colour by the number as shown, so "0.0%" stays neutral
  const v = n == null ? 0 : Number(n.toFixed(d));
  return v > 0 ? 'up' : v < 0 ? 'down' : '';
};
const etTime = (iso) => new Date(iso).toLocaleTimeString('en-US', {timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit'});
const localWhen = (iso) => new Date(iso.length === 16 ? iso + ':00Z' : iso).toLocaleString('en-US',
  {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});

const ICONS = {good: '✓', warning: '!', critical: '✕', info: 'i'};
const icon = (level) => el('span', {class: `sicon s-${level}`, 'aria-hidden': 'true', text: ICONS[level]});
const code = (t) => el('code', {text: t});
const numCell = (t) => el('td', {class: 'num', text: String(t)});

function meter(used, label) {
  const r = Math.max(0, Math.min(1, used || 0));
  const level = r >= 0.8 ? ' meter-critical' : r >= 0.5 ? ' meter-warning' : '';
  return el('div', {class: 'meter', role: 'meter', 'aria-label': label, 'aria-valuemin': 0,
                    'aria-valuemax': 100, 'aria-valuenow': Math.round(r * 100)},
    el('div', {class: 'meter-fill' + level, style: {width: `${r * 100}%`}}));
}
function check(met, text) {
  return el('span', {class: 'check' + (met ? ' check-yes' : '')},
    el('span', {class: 'check-icon', 'aria-hidden': 'true', text: met ? '✓' : '✕'}),
    el('span', {class: 'visually-hidden', text: met ? 'Yes: ' : 'No: '}), text);
}
function sparkline(values, label) {
  const pts = values.map((v, i) => [i, v]).filter(([, v]) => v != null);
  if (pts.length < 2) return '—';
  const W = 110, H = 28, pad = 4, vs = pts.map(([, v]) => v), lo = Math.min(...vs), hi = Math.max(...vs);
  const x = (i) => pad + i / (values.length - 1) * (W - 2 * pad);
  const y = (v) => pad + (hi - v) / (hi - lo || 1) * (H - 2 * pad);
  const d = pts.map(([i, v], k) => `${k ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join('');
  const [li, lv] = pts[pts.length - 1];
  return svg('svg', {class: 'spark', width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': label},
    svg('title', {text: label}),
    svg('path', {d, style: {fill: 'none', stroke: 'var(--muted)', strokeWidth: 1.5, strokeLinejoin: 'round'}}),
    svg('circle', {cx: x(li), cy: y(lv), r: 3, style: {fill: 'var(--series-1)'}}));
}
function srow(level, title, detail, extra) {
  return el('div', {class: 'srow'}, icon(level), el('div', null,
    el('div', {class: 'srow-title', text: title}), detail ? el('div', {class: 'srow-detail'}, detail) : null, extra));
}
async function getJSON(url) {
  const res = await fetch(url, {headers: {Accept: 'application/json'}});
  let body = {};
  try { body = await res.json(); } catch { /* not JSON */ }
  if (!res.ok || body.error) throw new Error(body.error || `HTTP ${res.status}`);
  return body;
}

/* ---------- Coin formatting (crypto and memecoin pages) ---------- */

const tiny = (n) => (n == null ? '—' : n > 0 && n < 0.01 ? '$' + n.toPrecision(3) : price(n));
const compact = (n) => (n == null ? '—' : '$' + Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1}).format(n));
const age = (h) => (h < 1 ? `${Math.max(1, Math.round(h * 60))} min` : h < 48 ? `${Math.round(h)} h` : `${Math.round(h / 24)} days`);
const changeCell = (n) => el('td', {class: `num ${dir(n, 1)}`, text: pct(n, 1)});
