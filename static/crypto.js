'use strict';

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

const state = {account: null, signals: null, prediction: null, openRuns: null};

/* ---------- 15-minute Bitcoin call ---------- */

async function loadPrediction() {
  try {
    state.prediction = await getJSON('/api/crypto/prediction');
    renderPrediction();
    renderCalls();
  } catch (e) {
    if (!state.prediction) mount('prediction', el('p', {class: 'empty', text: 'Could not load the prediction: ' + e.message}));
  }
}

function renderPrediction() {
  const p = state.prediction, cur = p.current;
  const end = new Date(p.window_end);
  const left = Math.max(0, Math.round((end - Date.now()) / 1000));
  const countdown = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')} left`;
  const windowText = `${etTime(p.window_start)}–${etTime(p.window_end)} ET · ${countdown}`;
  if (!cur) {
    mount('prediction', el('p', {class: 'empty', text: `Waiting for Coinbase to publish the candle that closed at ${etTime(p.window_start)} ET… retrying.`}));
    return;
  }
  const pUp = Number(cur.p_up), up = cur.call === 'UP';
  const start = Number(cur.start_price), live = p.live_price;
  const move = live != null ? live - start : null;
  const s = p.stats, line = (label, a) => el('div', null, el('div', {class: 'stat-label', text: label}),
    el('div', {class: 'stat-value', text: a ? `${a.accuracy.toFixed(1)}%` : '—'}),
    el('div', {class: 'srow-detail', text: a ? `${a.n} calls scored` : 'none scored yet'}));
  const recent = p.recent.slice(-32);
  mount('prediction',
    el('div', {class: 'call-row'},
      el('div', {class: 'call ' + (up ? 'up' : 'down')}, el('span', {class: 'arrow', 'aria-hidden': 'true', text: up ? '▲' : '▼'}), up ? 'UP' : 'DOWN'),
      el('div', {class: 'call-prob', text: `${(pUp * 100).toFixed(1)}% chance BTC ends this window higher`})),
    el('div', {class: 'call-window', id: 'call-window', text: windowText}),
    el('div', {class: 'pscale', role: 'img', 'aria-label': `Probability of up: ${(pUp * 100).toFixed(1)}%`},
      el('div', {class: 'pscale-track'}, el('div', {class: 'pscale-mid'}),
        el('div', {class: 'pscale-mark', style: {left: `${pUp * 100}%`}})),
      el('div', {class: 'pscale-labels'}, el('span', {text: '100% down'}), el('span', {text: '50 / 50'}), el('span', {text: '100% up'}))),
    el('div', {class: 'live'}, live == null ? `Window opened at ${price(start)}.` : [
      'BTC ', el('strong', {text: price(live)}), ' now · ',
      el('span', {class: dir(move), text: `${signedUsd(move)} (${pct(move / start * 100, 3)})`}),
      ` since the window opened at ${price(start)} · currently `,
      el('strong', {class: dir(move), text: move > 0 ? 'UP' : 'DOWN'})]),
    el('div', {class: 'mini-stats'}, line('Right, last 24 h', s.day), line('Right, last 7 days', s.week),
      line('Right, all time', s.all),
      el('div', null, el('div', {class: 'stat-label', text: 'Backtest'}), el('div', {class: 'stat-value', text: '52.1%'}),
        el('div', {class: 'srow-detail', text: '180 days; coin flip 50%'})),
      el('div', null, el('div', {class: 'stat-label', text: 'Paper bankroll'}),
        el('div', {class: 'stat-value', text: price(p.bets.bankroll)}),
        el('div', {class: 'srow-detail', text: `${p.bets.bets} bets, ${p.bets.won} won · ${signedUsd(p.bets.pnl)}` +
          (cur.stake ? ` · $${Number(cur.stake).toFixed(0)} on ${cur.call} now` : '')}))),
    recent.length ? [
      el('div', {class: 'strip', role: 'img', 'aria-label': 'Last calls: green right, red wrong'},
        recent.map((r) => el('span', {class: r.correct === 'True' ? 'hit' : r.correct === 'False' ? 'miss' : 'open',
          title: `${etTime(r.window_start)} ET: called ${r.call} (${(Number(r.p_up) * 100).toFixed(1)}%)` +
                 (r.outcome ? `, went ${r.outcome}` : ', still open'),
          text: r.correct === 'True' ? '✓' : r.correct === 'False' ? '✕' : '·'}))),
      el('div', {class: 'strip-legend', text: `Last ${recent.length} calls, oldest first: ✓ right, ✕ wrong, · still open. Calls are recorded while this page is open or the 15-minute job is installed.`})] : null);
}

function tickCountdown() {
  const p = state.prediction;
  const node = $('call-window');
  if (!p || !node) return;
  const left = Math.round((new Date(p.window_end) - Date.now()) / 1000);
  if (left <= -15) { loadPrediction(); return; }       // the next window: a fresh call
  const l = Math.max(0, left);
  node.textContent = `${etTime(p.window_start)}–${etTime(p.window_end)} ET · ${Math.floor(l / 60)}:${String(l % 60).padStart(2, '0')} left`;
}

function renderCalls() {
  const rows = state.prediction.recent.slice(-12).reverse();
  if (!rows.length) { mount('calls', el('p', {class: 'empty', text: 'No calls recorded yet.'})); return; }
  mount('calls', el('table', null,
    el('thead', null, el('tr', null, ['Window (ET)', 'Call', 'P(up)', 'BTC move', 'Result'].map((c, i) =>
      el('th', {class: i >= 2 && i <= 3 ? 'num' : null, text: c})))),
    el('tbody', null, rows.map((r) => {
      const move = r.end_price ? Number(r.end_price) - Number(r.start_price) : null;
      return el('tr', null,
        el('td', {text: `${etTime(r.window_start)}–${etTime(r.window_end)}`}),
        el('td', null, el('span', {class: r.call === 'UP' ? 'up' : 'down', text: r.call === 'UP' ? '▲ UP' : '▼ DOWN'})),
        numCell(`${(Number(r.p_up) * 100).toFixed(1)}%`),
        el('td', {class: 'num'}, move == null ? '—' : el('span', {class: dir(move), text: signedUsd(move)})),
        el('td', null, r.correct === 'True' ? check(true, 'right') : r.correct === 'False'
          ? el('span', {class: 'check'}, icon('critical'), 'wrong') : el('span', {class: 'muted', text: 'open'})));
    }))));
}

/* ---------- The crypto bot's account ---------- */

async function loadAccount() {
  document.body.classList.add('refreshing');
  try {
    state.account = await getJSON('/api/crypto/account');
    renderAccount();
    renderRuns(state.account.runs || []);
    $('updated').textContent = 'Updated ' + new Date().toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  } catch (e) {
    $('updated').textContent = 'Could not load: ' + e.message;
  } finally {
    document.body.classList.remove('refreshing');
  }
}

function renderAccount() {
  const a = state.account, alerts = [];
  $('run-btn').disabled = !a.configured;
  $('run-btn').title = a.configured ? 'Runs crypto_bot.py: it can place orders in its paper account'
                                    : 'Add the crypto bot\'s own paper-account keys first';
  if (!a.configured) {
    $('positions-card').hidden = true;
    mount('account', el('div', {class: 'setup'},
      srow('warning', 'Not set up yet', `The crypto bot trades ${usd(a.budget, 0)} on its own Alpaca paper account, never the stock bot's.`),
      el('ol', null,
        el('li', null, 'In Alpaca\'s dashboard, add a second paper account with $10,000 and create its API keys.'),
        el('li', null, 'Add them to ', code('.env'), ' as ', code('CRYPTO_ALPACA_API_KEY'), ' and ', code('CRYPTO_ALPACA_SECRET_KEY'), '.'),
        el('li', null, 'Restart the dashboard, then schedule it with ', code('./install_crypto_schedule.sh'), '.')),
      el('p', {class: 'note', text: 'Until then, Preview run tries the rules with your stock bot\'s paper keys, read-only. The coins table and the 15-minute call work without any keys.'})));
    mount('alerts');
    return;
  }
  if (a.error) { mount('account', srow('critical', 'Account problem', a.error)); return; }
  if (a.halted) alerts.push(el('div', {class: 'alert alert-critical', role: 'alert'}, icon('critical'),
    el('div', null, el('strong', {text: 'Crypto buying is halted. '}), `${a.halted}. Stops and exits still run. To clear it: `, code('python crypto_bot.py --resume'))));
  const unprotected = a.positions.filter((p) => !p.protected).map((p) => p.symbol);
  if (unprotected.length) alerts.push(el('div', {class: 'alert alert-critical', role: 'alert'}, icon('critical'),
    el('div', null, el('strong', {text: `No stop at Alpaca on ${unprotected.join(', ')}. `}), 'The next run (within 30 minutes) places one.')));
  mount('alerts', alerts);

  const dayUsed = a.day_change_pct == null ? 0 : Math.max(0, -a.day_change_pct) / a.limits.daily;
  const ddUsed = Math.max(0, -(a.drawdown_pct || 0)) / a.limits.drawdown;
  const hist = a.history.map((h) => h.v);
  mount('account',
    el('div', {class: 'tile-label', text: `Slice value (budget ${usd(a.budget, 0)})`}),
    el('div', {class: 'tile-value', text: usd(a.equity)}),
    el('div', {class: 'tile-sub'}, el('span', {class: dir(a.pnl), text: `${signedUsd(a.pnl)} (${pct(a.pnl_pct, 2)}) since it started`}),
      el('span', {text: `Cash ${usd(a.cash)} · ${a.positions.length} of ${a.max_positions} coins held`})),
    hist.length > 1 ? el('div', {style: {marginTop: '10px'}}, sparkline(hist.slice(-24 * 30), 'Slice value, last 30 days')) : null,
    el('div', {style: {marginTop: '8px'}},
      srow(a.halted ? 'critical' : 'good', a.halted ? 'Halted: no new buys' : 'Trading active', a.halted || 'Buys allowed. Stops and exits always run.'),
      srow(dayUsed >= 0.8 ? 'critical' : dayUsed >= 0.5 ? 'warning' : 'good', `${pct(a.day_change_pct, 2)} in 24 hours`,
        `Auto-halt at ${MINUS}${a.limits.daily}%`, meter(dayUsed, 'Share of the 24-hour loss limit used')),
      srow(ddUsed >= 0.8 ? 'critical' : ddUsed >= 0.5 ? 'warning' : 'good', `${pct(a.drawdown_pct, 1)} from peak`,
        `Auto-halt at ${MINUS}${a.limits.drawdown}% · peak ${usd(a.peak, 0)}`, meter(ddUsed, 'Share of the drawdown limit used'))));

  $('positions-card').hidden = !a.positions.length;
  if (a.positions.length) {
    $('positions-sub').textContent = `${a.positions.length} open · stops are stop-limit orders held at Alpaca`;
    mount('positions', el('table', null,
      el('thead', null, el('tr', null, ['Coin', 'Quantity', 'Entry', 'Price', 'Value', 'Unrealized P&L', 'Stop at Alpaca', 'Room to stop']
        .map((c, i) => el('th', {class: i ? 'num' : null, text: c})))),
      el('tbody', null, a.positions.map((p) => el('tr', null,
        el('td', null, el('span', {class: 'ticker', text: p.symbol})),
        numCell(p.qty), numCell(price(p.entry)), numCell(price(p.price)), numCell(usd(p.value)),
        el('td', {class: 'num'}, el('span', {class: dir(p.pnl), text: `${signedUsd(p.pnl)} (${pct(p.pnl_pct, 1)})`})),
        el('td', {class: 'num'}, p.stop != null ? price(p.stop) : el('span', {class: 'check'}, icon('critical'), 'not set')),
        numCell(p.room_to_stop_pct != null ? `${p.room_to_stop_pct.toFixed(1)}% away` : '—'))))));
  }
}

/* ---------- Coins ---------- */

async function loadSignals() {
  try {
    state.signals = await getJSON('/api/crypto/signals');
    renderSignals();
  } catch (e) {
    if (!state.signals) mount('signals', el('p', {class: 'empty', text: 'Could not load coin data: ' + e.message}));
  }
}

function renderSignals() {
  const {rows, rules} = state.signals;
  $('signals-sub').textContent = `A buy needs all three: the hourly close breaks the ${rules.breakout_days}-day high, ` +
    `the price is above its ~${rules.slow_days}-day average, and the ${rules.fast_days}-day average is above that. ` +
    `It exits below the ${rules.exit_days}-day low or at its trailing stop.`;
  const head = ['Coin', 'Price', '20 days', [`Breakout`, el('small', {text: `${rules.breakout_days}-day high`})],
    ['Uptrend', el('small', {text: `above ~${rules.slow_days}-day avg`})], ['Trend order', el('small', {text: `${rules.fast_days}-day above ${rules.slow_days}-day`})],
    ['Exit line', el('small', {text: `${rules.exit_days}-day low`})], ['Stop if bought', el('small', {text: 'trailing'})], 'Signal'];
  mount('signals', el('table', null,
    el('thead', null, el('tr', null, head.map((c, i) => el('th', {class: i === 1 ? 'num' : null}, c)))),
    el('tbody', null, rows.map((r) => r.error
      ? el('tr', null, el('td', null, el('span', {class: 'ticker', text: r.symbol})), el('td', {colspan: head.length - 1, class: 'muted', text: r.error}))
      : el('tr', null,
          el('td', null, el('span', {class: 'ticker', text: r.symbol.replace('/USD', '')})),
          el('td', {class: 'num'}, price(r.price), el('div', {class: `small ${dir(r.change_24h, 1)}`, text: `${pct(r.change_24h, 1)} 24 h`})),
          el('td', null, sparkline(r.spark, `${r.symbol}, last 20 days`)),
          el('td', null, check(r.to_breakout_pct <= 0, r.to_breakout_pct <= 0 ? 'broke out' : `needs ${pct(r.to_breakout_pct, 1)}`)),
          el('td', null, check(r.above_slow, pct(r.slow_gap_pct, 1))),
          el('td', null, check(r.fast_above_slow, r.fast_above_slow ? 'yes' : 'no')),
          el('td', null, el('span', {class: 'small', text: `${pct(r.above_exit_pct, 1)} above`})),
          numCell(`~${r.stop_pct}% below`),
          el('td', null, el('span', {class: `signal signal-${r.signal}`, text: r.signal === 'none' ? 'none' : r.signal.toUpperCase()})))))));
}

/* ---------- Watch-only coins (never traded) ---------- */

const tiny = (n) => (n == null ? '—' : n > 0 && n < 0.01 ? '$' + n.toPrecision(3) : price(n));
const compact = (n) => (n == null ? '—' : '$' + Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1}).format(n));
const age = (h) => (h < 1 ? `${Math.max(1, Math.round(h * 60))} min` : h < 48 ? `${Math.round(h)} h` : `${Math.round(h / 24)} days`);
const changeCell = (n) => el('td', {class: `num ${dir(n, 1)}`, text: pct(n, 1)});

async function loadWatch() {
  try {
    renderWatch(await getJSON('/api/crypto/watch'));
  } catch (e) {
    mount('watch-alpaca', el('p', {class: 'empty', text: 'Could not load: ' + e.message}));
    mount('watch-new', el('p', {class: 'empty', text: 'Could not load: ' + e.message}));
  }
}

function renderWatch(w) {
  const coin = (s) => el('span', {class: 'ticker', text: s.replace('/USD', '')});
  mount('watch-alpaca', w.alpaca_error ? el('p', {class: 'empty', text: 'Could not load Alpaca prices: ' + w.alpaca_error}) :
    el('table', null,
      el('thead', null, el('tr', null, ['Coin', 'Price', '24 h', '7 days', 'Last 7 days'].map((c, i) =>
        el('th', {class: i >= 1 && i <= 3 ? 'num' : null, text: c})))),
      el('tbody', null, w.alpaca.map((r) => r.error
        ? el('tr', null, el('td', null, coin(r.symbol)), el('td', {colspan: 4, class: 'muted', text: r.error}))
        : el('tr', null, el('td', null, coin(r.symbol)), el('td', {class: 'num', text: tiny(r.price)}),
            changeCell(r.change_24h), changeCell(r.change_7d), el('td', null, sparkline(r.spark, `${r.symbol}, last 7 days`)))))));

  if (w.new_error) { mount('watch-new', el('p', {class: 'empty', text: 'Could not load DexScreener: ' + w.new_error})); return; }
  if (!w.new.length) {
    mount('watch-new', el('p', {class: 'empty', text: `None of the newest coins has ${compact(w.min_liquidity)} of trading money behind it right now.`}));
    return;
  }
  mount('watch-new', el('table', null,
    el('thead', null, el('tr', null, ['Coin', 'Chain', 'Age', 'Price', '24 h', ['Liquidity', el('small', {text: 'money to trade against'})], 'Market cap', ''].map((c, i) =>
      el('th', {class: i >= 3 && i <= 6 ? 'num' : null}, c)))),
    el('tbody', null, w.new.map((r) => el('tr', null,
      el('td', null, el('span', {class: 'ticker', text: r.symbol}),
        r.name.toLowerCase() !== r.symbol.toLowerCase() ? el('div', {class: 'small muted', text: r.name}) : null),
      el('td', {text: r.chain}), el('td', {text: age(r.age_hours)}), el('td', {class: 'num', text: tiny(r.price)}),
      changeCell(r.change_24h), el('td', {class: 'num', text: compact(r.liquidity)}), el('td', {class: 'num', text: compact(r.market_cap)}),
      el('td', null, r.url.startsWith('https://dexscreener.com/')
        ? el('a', {href: r.url, target: '_blank', rel: 'noopener noreferrer', text: 'Chart'}) : null))))));
}

/* ---------- Runs ---------- */

function renderRuns(runs) {
  if (!runs.length) { mount('runs', el('p', {class: 'empty', text: 'No runs yet. Preview run shows what it would do now.'})); return; }
  if (!state.openRuns) state.openRuns = new Set([runs[0].start]);
  mount('runs', runs.map((run) => {
    const bad = ['crashed', 'refused to run', 'did not finish'].includes(run.status);
    const level = bad ? 'critical' : run.errors ? 'warning' : 'good';
    const d = el('details', {class: 'run', open: state.openRuns.has(run.start)},
      el('summary', null, icon(level), el('span', null, el('span', {class: 'when', text: localWhen(run.start)}),
        el('span', {class: 'what', text: ` · ${run.status}`})), el('span', {class: 'what', text: run.errors ? `${run.errors} errors` : ''})),
      run.lines.length ? el('div', {class: 'log'}, run.lines.map((l) => el('div', null,
        el('span', {class: 't', text: l.time.slice(11, 16)}), el('span', {class: `lv lv-${l.level}`, text: l.level.toLowerCase().slice(0, 5)}),
        el('span', {class: /BUY|SELL|STOP/.test(l.msg) ? 'trade' : null, text: l.msg})))) : el('p', {class: 'sub', text: 'Nothing logged beyond the header.'}));
    d.addEventListener('toggle', () => (d.open ? state.openRuns.add(run.start) : state.openRuns.delete(run.start)));
    return d;
  }));
}

/* ---------- Run buttons ---------- */

async function runBot(dry) {
  if (!dry && !confirm('Run the crypto bot now? It can place orders in its own paper account.')) return;
  const buttons = [$('preview-btn'), $('run-btn')];
  $('run-title').textContent = dry ? 'Crypto preview run (dry run: no orders, nothing saved)' : 'Crypto run';
  $('run-output').textContent = 'Running… loading 100 days of hourly bars for 8 coins.';
  if (!$('run-dialog').open) $('run-dialog').showModal();
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const res = await fetch('/api/crypto/run', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({dry})});
    const body = await res.json().catch(() => ({}));
    $('run-output').textContent = (res.ok && body.ok !== false ? '' : 'The run ended with an error.\n\n') + ((body.output || '').trim() || '(no output)');
  } catch (e) {
    $('run-output').textContent = 'Could not start the run: ' + e.message;
  } finally {
    $('preview-btn').disabled = false;
    loadAccount();
  }
}

$('preview-btn').addEventListener('click', () => runBot(true));
$('run-btn').addEventListener('click', () => runBot(false));
$('run-close').addEventListener('click', () => $('run-dialog').close());
const theme = new URLSearchParams(location.search).get('theme');
if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;

loadPrediction();
loadAccount();
loadSignals();
loadWatch();
setInterval(loadWatch, 5 * 60 * 1000);
setInterval(tickCountdown, 1000);
setInterval(loadPrediction, 60 * 1000);
setInterval(loadAccount, 60 * 1000);
setInterval(loadSignals, 5 * 60 * 1000);
