import os, time, sys, subprocess, threading, webbrowser
from datetime import datetime
from flask import Flask, jsonify
from common import BASE_DIR, CONFIG, get_client, open_trailing_stops, stop_level, trading_mode
from safety import halt_reason
from strategy import compute_signals, get_data, split_incomplete_bar, strategy_params

TICKERS          = CONFIG['tickers']
PARAMS           = strategy_params(CONFIG)
STARTING_CAPITAL = CONFIG['starting_capital']
IDLE             = CONFIG.get('idle_cash_ticker')
PORT             = 5001
app = Flask(__name__)

# --- Signal cache: fetches all tickers once, reuses for 5 minutes ---
_cache = {}
_cache_time = 0

def get_signals():
    global _cache, _cache_time
    if time.time() - _cache_time < 300:
        return _cache
    result = {}
    for ticker in TICKERS:
        try:
            # Same inputs as trader.py: signals from the last *completed* bar
            completed, live_price = split_incomplete_bar(get_data(ticker, period='2y'))
            df  = compute_signals(completed, **PARAMS)
            row = df.iloc[-1]
            result[ticker] = {
                'price':      round(live_price, 2),
                'rsi':        round(float(row['rsi']), 1),
                'rsi_signal': row['rsi_signal'],
                'sma_signal': row['sma_signal'],
                'bar_date':   df.index[-1].strftime('%b %d')
            }
        except Exception:
            result[ticker] = {'price': None, 'rsi': None, 'bar_date': None,
                              'rsi_signal': 'error', 'sma_signal': 'error'}
    _cache = result
    _cache_time = time.time()
    return result

@app.route('/api/data')
def api_data():
    try:
        client  = get_client()
        account = client.get_account()
        pv      = float(account.portfolio_value)
        cash    = float(account.cash)
        stops   = open_trailing_stops(client)

        positions = []
        for p in client.get_all_positions():
            entry   = float(p.avg_entry_price)
            current = float(p.current_price)
            stop    = stop_level(stops.get(p.symbol))   # live trailing stop held at Alpaca
            positions.append({
                'symbol':  p.symbol,
                'qty':     int(float(p.qty)),
                'entry':   round(entry, 2),
                'current': round(current, 2),
                'pnl':     round(float(p.unrealized_pl), 2),
                'pnl_pct': round((current - entry) / entry * 100, 2),
                'stop':    round(stop, 2) if stop else None,
                'idle':    p.symbol == IDLE,   # parked idle cash, intentionally has no stop
                'value':   round(float(p.market_value), 2)
            })

        try:
            with open(os.path.join(BASE_DIR, 'trades.log')) as f:
                log = [l.strip() for l in f.readlines()[-15:] if l.strip()]
        except OSError:
            log = []

        return jsonify({
            'portfolio_value': round(pv, 2),
            'cash':            round(cash, 2),
            'total_pnl':       round(pv - STARTING_CAPITAL, 2),
            'total_pnl_pct':   round((pv - STARTING_CAPITAL) / STARTING_CAPITAL * 100, 2),
            'max_positions':   CONFIG['max_positions'],
            'mode':            trading_mode(),
            'halted':          halt_reason(),
            'rsi_oversold':    CONFIG['rsi_oversold'],
            'rsi_overbought':  CONFIG['rsi_overbought'],
            'positions':       positions,
            'signals':         get_signals(),
            'log':             log,
            'updated':         datetime.now().strftime('%I:%M:%S %p')
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/run')
def api_run():
    try:
        result = subprocess.run(
            [sys.executable, os.path.join(BASE_DIR, 'trader.py')],
            capture_output=True, text=True, timeout=300,   # waits for fills now
            cwd=BASE_DIR
        )
        return jsonify({'status': 'ok', 'output': result.stdout + result.stderr})
    except Exception as e:
        return jsonify({'status': 'error', 'output': str(e)})

@app.route('/')
def index():
    return HTML

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Trading Bot</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#0d1117;color:#e6edf3;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}
.nav{background:#161b22;border-bottom:1px solid #30363d;padding:16px 24px;display:flex;justify-content:space-between;align-items:center}
.nav-title{font-size:18px;font-weight:600}
.nav-right{display:flex;align-items:center;gap:12px}
.updated{font-size:12px;color:#8b949e}
.btn{padding:8px 16px;border-radius:6px;border:none;cursor:pointer;font-size:14px;font-weight:500}
.btn-run{background:#238636;color:#fff}.btn-run:hover{background:#2ea043}
.btn-run:disabled{background:#21262d;color:#8b949e;cursor:not-allowed}
.btn-ref{background:#21262d;color:#e6edf3;border:1px solid #30363d}.btn-ref:hover{background:#30363d}
.main{padding:24px;max-width:1200px;margin:0 auto}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-bottom:20px}
.stat{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:20px}
.stat-label{font-size:11px;color:#8b949e;margin-bottom:8px}
.stat-value{font-size:22px;font-weight:600}
.stat-sub{font-size:12px;color:#8b949e;margin-top:4px}
.section{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:20px;margin-bottom:20px}
.section-title{font-size:11px;font-weight:600;color:#8b949e;margin-bottom:16px}
table{width:100%;border-collapse:collapse}
th{font-size:12px;color:#8b949e;text-align:left;padding:8px 12px;border-bottom:1px solid #30363d;font-weight:500}
td{padding:12px;border-bottom:1px solid #21262d;font-size:14px}
tr:last-child td{border-bottom:none}
.green{color:#3fb950}.red{color:#f85149}.gray{color:#8b949e}
.signals-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.sig-card{background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:16px}
.sig-ticker{font-size:16px;font-weight:600;margin-bottom:3px}
.sig-price{font-size:13px;color:#8b949e;margin-bottom:8px}
.sig-rsi{font-size:13px;margin-bottom:8px}
.badges{display:flex;gap:6px;flex-wrap:wrap}
.badge{font-size:11px;padding:3px 8px;border-radius:4px;font-weight:500}
.b-buy{background:#1a4731;color:#3fb950}
.b-sell{background:#3d1f1f;color:#f85149}
.b-none{background:#21262d;color:#8b949e}
.b-error{background:#3d2a1a;color:#d29922}
.log-box{background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:12px;max-height:240px;overflow-y:auto;font-family:'SF Mono',Monaco,monospace;font-size:12px}
.log-line{padding:2px 0;color:#8b949e}
.log-buy{color:#3fb950}.log-sell{color:#f85149}.log-stop{color:#d29922}
.empty{text-align:center;padding:32px;color:#8b949e;font-size:14px}
.spinner{display:inline-block;width:11px;height:11px;border:2px solid rgba(255,255,255,.3);border-top-color:#fff;border-radius:50%;animation:spin .7s linear infinite;margin-right:6px;vertical-align:middle}
@keyframes spin{to{transform:rotate(360deg)}}
</style>
</head>
<body>
<div class="nav">
  <div class="nav-title">Trading Bot</div>
  <div class="nav-right">
    <span class="updated" id="updated">Loading...</span>
    <button class="btn btn-ref" onclick="loadData()">Refresh</button>
    <button class="btn btn-run" id="run-btn" onclick="runBot()">Run Bot Now</button>
  </div>
</div>

<div class="main">
  <div id="halt-banner" style="display:none;background:#3d1f1f;border:1px solid #f85149;color:#f85149;border-radius:10px;padding:14px 20px;margin-bottom:20px;font-size:14px"></div>
  <div class="stats">
    <div class="stat"><div class="stat-label">Portfolio value</div><div class="stat-value" id="pv">—</div></div>
    <div class="stat"><div class="stat-label">Cash available</div><div class="stat-value" id="cash">—</div></div>
    <div class="stat"><div class="stat-label">Total P&amp;L</div><div class="stat-value" id="pnl">—</div><div class="stat-sub" id="pnl-pct">—</div></div>
    <div class="stat"><div class="stat-label">Positions</div><div class="stat-value" id="pos-count">—</div><div class="stat-sub" id="slots">—</div></div>
  </div>

  <div class="section">
    <div class="section-title">Open positions</div>
    <div id="positions"><div class="empty">Loading...</div></div>
  </div>

  <div class="section">
    <div class="section-title">Market signals (from the last completed daily bar)</div>
    <div class="signals-grid" id="signals"><div class="empty">Loading signals — this takes ~10 seconds on first load...</div></div>
  </div>

  <div class="section">
    <div class="section-title">Trade log</div>
    <div class="log-box" id="log"></div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);

function fmtUSD(n) {
  return '$' + Math.abs(n).toLocaleString('en-US', {minimumFractionDigits:2, maximumFractionDigits:2});
}
function colorCls(n) { return n > 0 ? 'green' : n < 0 ? 'red' : 'gray'; }
function badgeCls(s) {
  if (s==='buy') return 'b-buy';
  if (s==='sell') return 'b-sell';
  if (s==='error') return 'b-error';
  return 'b-none';
}

function renderPositions(positions) {
  if (!positions.length) {
    $('positions').innerHTML = '<div class="empty">No open positions</div>';
    return;
  }
  let h = '<table><thead><tr><th>Symbol</th><th>Shares</th><th>Entry</th><th>Current</th><th>P&amp;L</th><th>P&amp;L %</th><th>Trailing stop</th><th>Value</th></tr></thead><tbody>';
  for (const p of positions) {
    const c = colorCls(p.pnl);
    h += `<tr>
      <td><strong>${p.symbol}</strong></td>
      <td>${p.qty}</td>
      <td>${fmtUSD(p.entry)}</td>
      <td>${fmtUSD(p.current)}</td>
      <td class="${c}">${p.pnl>=0?'+':'-'}${fmtUSD(p.pnl)}</td>
      <td class="${c}">${p.pnl_pct>=0?'+':''}${p.pnl_pct.toFixed(2)}%</td>
      <td class="${p.idle ? 'gray' : 'red'}">${p.idle ? 'idle cash' : p.stop != null ? fmtUSD(p.stop) : 'NOT SET'}</td>
      <td>${fmtUSD(p.value)}</td>
    </tr>`;
  }
  $('positions').innerHTML = h + '</tbody></table>';
}

function renderSignals(signals, oversold, overbought) {
  let h = '';
  for (const [ticker, s] of Object.entries(signals)) {
    const rsiCls = !s.rsi ? 'gray' : s.rsi < oversold ? 'green' : s.rsi > overbought ? 'red' : 'gray';
    h += `<div class="sig-card">
      <div class="sig-ticker">${ticker}</div>
      <div class="sig-price">${s.price ? '$'+s.price.toLocaleString() : '—'}</div>
      <div class="sig-rsi">RSI: <span class="${rsiCls}">${s.rsi||'—'}</span>${s.bar_date ? ` <span class="gray">(${s.bar_date} close)</span>` : ''}</div>
      <div class="badges">
        <span class="badge ${badgeCls(s.rsi_signal)}">RSI: ${s.rsi_signal.toUpperCase()}</span>
        <span class="badge ${badgeCls(s.sma_signal)}">SMA: ${s.sma_signal.toUpperCase()}</span>
      </div>
    </div>`;
  }
  $('signals').innerHTML = h;
}

function renderLog(lines) {
  if (!lines.length) { $('log').innerHTML = '<div class="log-line">No entries yet</div>'; return; }
  let h = '';
  for (const line of lines) {
    let cls = 'log-line';
    if (line.includes('BUY'))  cls += ' log-buy';
    else if (line.includes('SELL')) cls += ' log-sell';
    else if (line.includes('STOP')) cls += ' log-stop';
    h += `<div class="${cls}">${line}</div>`;
  }
  const box = $('log');
  box.innerHTML = h;
  box.scrollTop = box.scrollHeight;
}

async function loadData() {
  try {
    const d = await fetch('/api/data').then(r => r.json());
    if (d.error) { $('updated').textContent = 'Error: ' + d.error; return; }

    $('updated').textContent = d.mode.toUpperCase() + ' · Updated ' + d.updated;
    const banner = $('halt-banner');
    banner.style.display = d.halted ? 'block' : 'none';
    banner.textContent = d.halted ? 'HALTED — no new buys (stops and exits still active): ' + d.halted
                                    + '  ·  run `python trader.py --resume` to clear' : '';
    $('pv').textContent   = '$' + d.portfolio_value.toLocaleString('en-US', {minimumFractionDigits:2});
    $('cash').textContent = '$' + d.cash.toLocaleString('en-US', {minimumFractionDigits:2});

    const pnlEl = $('pnl');
    pnlEl.textContent  = (d.total_pnl >= 0 ? '+' : '-') + fmtUSD(d.total_pnl);
    pnlEl.className    = 'stat-value ' + colorCls(d.total_pnl);
    $('pnl-pct').textContent = (d.total_pnl_pct >= 0 ? '+' : '') + d.total_pnl_pct.toFixed(2) + '%';
    $('pos-count').textContent = d.positions.filter(p => !p.idle).length;
    $('slots').textContent = 'of ' + d.max_positions + ' slots';

    renderPositions(d.positions);
    renderSignals(d.signals, d.rsi_oversold, d.rsi_overbought);
    renderLog(d.log);
  } catch(e) {
    $('updated').textContent = 'Connection error';
  }
}

async function runBot() {
  const btn = $('run-btn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>Running...';
  try {
    await fetch('/api/run');
    await loadData();
  } catch(e) {}
  btn.disabled = false;
  btn.textContent = 'Run Bot Now';
}

loadData();
setInterval(loadData, 60000);
</script>
</body>
</html>"""

if __name__ == '__main__':
    threading.Timer(1.5, lambda: webbrowser.open(f'http://localhost:{PORT}')).start()
    print(f"Dashboard running at http://localhost:{PORT}  —  press Ctrl+C to stop")
    app.run(debug=False, port=PORT, use_reloader=False)