'use strict';
/* Helpers ($, el, mount, price, pct, getJSON...) come from common.js, loaded first. */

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
  if (left <= -15) {                                   // the next window: a fresh call, asked for once;
    state.prediction = null;                           // if it fails, the 60-second poll retries
    loadPrediction();
    return;
  }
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
      el('p', {class: 'note', text: 'Until then, Preview run tries the rules with your stock bot\'s paper keys, read-only. The Bitcoin rule panel and the 15-minute call work without any keys.'})));
    mount('alerts');
    return;
  }
  if (a.error) { mount('account', srow('critical', 'Account problem', a.error)); return; }
  if (a.halted) alerts.push(el('div', {class: 'alert alert-critical', role: 'alert'}, icon('critical'),
    el('div', null, el('strong', {text: 'Crypto buying is halted. '}), `${a.halted}. Sells still run. To clear it: `, code('python crypto_bot.py --resume'))));
  mount('alerts', alerts);
  const holding = a.positions.some((p) => p.symbol === a.coin);

  const dayUsed = a.day_change_pct == null ? 0 : Math.max(0, -a.day_change_pct) / a.limits.daily;
  const ddUsed = Math.max(0, -(a.drawdown_pct || 0)) / a.limits.drawdown;
  const hist = a.history.map((h) => h.v);
  mount('account',
    el('div', {class: 'tile-label', text: `Slice value (budget ${usd(a.budget, 0)})`}),
    el('div', {class: 'tile-value', text: usd(a.equity)}),
    el('div', {class: 'tile-sub'}, el('span', {class: dir(a.pnl), text: `${signedUsd(a.pnl)} (${pct(a.pnl_pct, 2)}) since it started`}),
      el('span', {text: `Cash ${usd(a.cash)} · ${holding ? `holding ${a.coin.replace('/USD', '')}` : 'in cash'}`})),
    hist.length > 1 ? el('div', {style: {marginTop: '10px'}}, sparkline(hist.slice(-24 * 30), 'Slice value, last 30 days')) : null,
    el('div', {style: {marginTop: '8px'}},
      srow(a.halted ? 'critical' : 'good', a.halted ? 'Halted: no new buys' : 'Trading active', a.halted || 'Buys allowed. Sells always run.'),
      srow(dayUsed >= 0.8 ? 'critical' : dayUsed >= 0.5 ? 'warning' : 'good', `${pct(a.day_change_pct, 2)} in 24 hours`,
        `Auto-halt at ${MINUS}${a.limits.daily}%`, meter(dayUsed, 'Share of the 24-hour loss limit used')),
      srow(ddUsed >= 0.8 ? 'critical' : ddUsed >= 0.5 ? 'warning' : 'good', `${pct(a.drawdown_pct, 1)} from peak`,
        `Auto-halt at ${MINUS}${a.limits.drawdown}% · peak ${usd(a.peak, 0)}`, meter(ddUsed, 'Share of the drawdown limit used'))));

  $('positions-card').hidden = !a.positions.length;
  if (a.positions.length) {
    $('positions-sub').textContent = 'No stop orders: the daily check sells when the rule says cash';
    mount('positions', el('table', null,
      el('thead', null, el('tr', null, ['Coin', 'Quantity', 'Entry', 'Price', 'Value', 'Unrealized P&L']
        .map((c, i) => el('th', {class: i ? 'num' : null, text: c})))),
      el('tbody', null, a.positions.map((p) => el('tr', null,
        el('td', null, el('span', {class: 'ticker', text: p.symbol})),
        numCell(p.qty), numCell(price(p.entry)), numCell(price(p.price)), numCell(usd(p.value)),
        el('td', {class: 'num'}, el('span', {class: dir(p.pnl), text: `${signedUsd(p.pnl)} (${pct(p.pnl_pct, 1)})`})))))));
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

function twoLines(a, b, label) {
  const vals = [...a, ...b].filter((v) => v != null);
  if (vals.length < 4) return '—';
  const W = 640, H = 120, pad = 6, lo = Math.min(...vals), hi = Math.max(...vals);
  const x = (i) => pad + i / (a.length - 1) * (W - 2 * pad);
  const y = (v) => pad + (hi - v) / (hi - lo || 1) * (H - 2 * pad);
  const path = (s) => s.map((v, i) => (v == null ? '' : `${i && s[i - 1] != null ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`)).join('');
  return svg('svg', {class: 'trend-chart', viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'none', role: 'img', 'aria-label': label,
                     style: {width: '100%', height: `${H}px`}},
    svg('title', {text: label}),
    svg('path', {d: path(b), style: {fill: 'none', stroke: 'var(--muted)', strokeWidth: 1.5, strokeDasharray: '4 3'}}),
    svg('path', {d: path(a), style: {fill: 'none', stroke: 'var(--series-1)', strokeWidth: 1.75, strokeLinejoin: 'round'}}));
}

function renderSignals() {
  const r = state.signals, coin = r.coin.replace('/USD', '');
  $('signals-sub').textContent = `Holds ${coin} while its daily close (UTC) is above its ${r.days}-day average, ` +
    'otherwise cash. Checked every 30 minutes, but it only trades when a daily close crosses the average: about 7 times a year.';
  const side = r.gap_pct >= 0 ? 'above' : 'below';
  mount('signals',
    srow(r.hold ? 'good' : 'info', r.hold ? `The rule says: hold ${coin}` : 'The rule says: hold cash',
      `${coin} closed ${price(r.close)} on ${r.day} (UTC), ${pct(Math.abs(r.gap_pct), 1).replace('+', '')} ${side} ` +
      `its ${r.days}-day average of ${price(r.average)}.`),
    r.price != null ? el('p', {class: 'note', text: `Now ${price(r.price)}, ${pct(r.live_gap_pct, 1)} vs the average. ` +
      'Moves during the day don\'t count until the daily close.'}) : null,
    el('div', {style: {marginTop: '10px'}}, twoLines(r.closes, r.averages, `${coin} daily close and ${r.days}-day average, last year`)),
    el('p', {class: 'note'}, el('span', {style: {color: 'var(--series-1)'}, text: '━ daily close'}), '   ',
      el('span', {class: 'muted', text: `┅ ${r.days}-day average`}), ' · last 12 months'));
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
  $('run-output').textContent = 'Running… loading daily Bitcoin prices.';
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
setInterval(tickCountdown, 1000);
setInterval(loadPrediction, 60 * 1000);
setInterval(loadAccount, 60 * 1000);
setInterval(loadSignals, 5 * 60 * 1000);
