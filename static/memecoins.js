'use strict';
/* The Memecoins page. Helpers ($, el, mount, price, pct, tiny, compact, age...) come from common.js. */

const axiom = (mint) => `https://axiom.trade/token/${encodeURIComponent(mint)}?chain=sol`;   // Axiom links by coin address
const VERDICT = {pass: ['good', 'Passes the basic checks'], risky: ['warning', 'Risky'], fail: ['critical', 'Fails']};
const hoursSince = (iso) => (Date.now() - new Date(iso)) / 3.6e6;
const link = (href, text) => el('a', {href, target: '_blank', rel: 'noopener noreferrer', text});

const X_LABEL = {account: 'X', post: 'X post', community: 'X community'};
const xText = (x) => (x.kind === 'community' ? 'X community' : x.kind === 'post' ? `post by @${x.handle}` : `@${x.handle}`);

function links(mint, pair, x) {
  const m = encodeURIComponent(mint);
  return el('div', {class: 'links small'},
    link(axiom(mint), 'Axiom'), ' · ',
    x ? [link(x.url, X_LABEL[x.kind]), ' · '] : null,
    link(`https://dexscreener.com/solana/${pair ? encodeURIComponent(pair) : m}`, 'Chart'), ' · ',
    link(`https://rugcheck.xyz/tokens/${m}`, 'RugCheck'), ' · ',
    link(`https://solscan.io/token/${m}`, 'Solscan'));
}

function coinCell(c) {
  const name = c.name && c.name.toLowerCase() !== (c.symbol || '').toLowerCase() ? el('div', {class: 'small muted', text: c.name}) : null;
  return el('td', null, el('span', {class: 'ticker', text: c.symbol || c.mint.slice(0, 6)}), name);
}

const wallets = (n) => `${n} wallet${n === 1 ? '' : 's'}`;
const group = (label, g) => `${label}: ${g.bought_pct}% · ${wallets(g.wallets)}` + (g.held_pct == null ? '' : `, hold ${g.held_pct}%`);

function earlyCell(c) {
  const lines = [];
  if (c.bundle) lines.push(group('Bundle', c.bundle));
  if (c.snipers && c.snipers.wallets) lines.push(group('Snipers', c.snipers));
  if (c.holdings && c.holdings.insiders_pct) lines.push(`Insiders: ${wallets(c.holdings.insider_wallets)} hold ${c.holdings.insiders_pct}%`);
  if (c.holdings && c.holdings.creator_pct) lines.push(`Creator still holds ${c.holdings.creator_pct}%`);
  if (c.funding && c.funding.wallets) lines.push([`${wallets(c.funding.wallets)} funded by `,
    link(`https://solscan.io/account/${encodeURIComponent(c.funding.funder)}`, 'one wallet')]);
  else if (c.funding && c.funding.status && c.funding.status !== 'checked') lines.push(`Funders: ${c.funding.traced} traced, then ${c.funding.status}`);
  if (c.creator) lines.push(`Creator: ${c.creator.other_coins} other coins, ${c.creator.last_day} in the last day`);
  if (c.volume && c.volume.avg_trade_usd != null) lines.push(`${c.volume.trades_1h.toLocaleString()} trades in 1 h, avg $${c.volume.avg_trade_usd}`);
  if (!lines.length) return el('td', {class: 'small muted', text: 'not traced'});
  return el('td', {class: 'small'}, lines.map((l, i) => el('div', {class: i ? 'muted' : null}, l)));
}

const move = (c, label) => (c[`price_${label}`] == null || !c.price_checked ? null : (c[`price_${label}`] / c.price_checked - 1) * 100);

function renderFeed(s) {
  const f = s.feed, checked = s.coins.filter((c) => c.checked).length;
  const quiet = f.last_message && hoursSince(f.last_message) > 0.25;
  mount('feed',
    srow(f.connected && !quiet ? 'good' : 'warning', f.connected ? (quiet ? 'Connected, but quiet for 15+ minutes' : 'Listening to pump.fun') : 'Reconnecting to pump.fun…',
      `${f.launches_seen.toLocaleString()} launches and ${f.graduations_seen} graduations seen since the dashboard started` +
      (f.since ? ` (${localWhen(f.since)})` : '') + ` · ${checked} graduates checked in the last 7 days`));
}

const LISTS = [['risky', 'Risky', 'No risky coins in the last 7 days.'], ['fail', 'Fails', 'No failed coins in the last 7 days.'],
  ['waiting', 'Waiting','Nothing waiting. Graduates show up here until their check.']];
let shown = 'risky', last = null;   // which list the tabs show; the last scanner state, to switch tabs without refetching
const PAGE = 10, limits = {};        // rows each list shows; "Load more" adds another PAGE
const listOf = (c) => (c.checked ? c.verdict : 'waiting');

function paged(id, s, coins, key, empty) {
  const n = limits[key] || PAGE;
  mount(id, coins.length ? coinsTable(s, coins.slice(0, n)) : el('p', {class: 'empty', text: empty}));
  mount(`${id}-more`, coins.length > n ? [
    el('button', {type: 'button', class: 'btn', 'data-more': key, 'aria-controls': id}, `Load ${Math.min(PAGE, coins.length - n)} more`),
    el('span', {class: 'small muted', text: `Showing ${n} of ${coins.length}`})] : null);
}

function renderCoins(s) {
  last = s;
  const by = (v) => s.coins.filter((c) => listOf(c) === v);
  paged('passed', s, by('pass'), 'pass', 'None in the last 7 days. Most graduates fail or are risky.');
  mount('coins-tabs', LISTS.map(([v, label]) =>
    el('button', {type: 'button', class: 'link-btn', 'data-list': v, 'aria-pressed': String(v === shown), 'aria-controls': 'coins'}, `${label} (${by(v).length})`)));
  paged('coins', s, by(shown), shown, s.coins.length ? LISTS.find(([v]) => v === shown)[2] : 'No graduates yet. They come every few minutes to an hour, depending on the market.');
}

$('page').addEventListener('click', (e) => {
  const tab = e.target.closest('button[data-list]'), more = e.target.closest('button[data-more]');
  if (!last || !(tab || more)) return;
  if (tab) shown = tab.dataset.list;
  else limits[more.dataset.more] = (limits[more.dataset.more] || PAGE) + PAGE;
  renderCoins(last);
  // the buttons were rebuilt, so keep keyboard focus where it was (on the tab, or on Load more while there's more)
  const again = tab ? $('coins-tabs').querySelector(`[data-list="${shown}"]`) : document.querySelector(`[data-more="${more.dataset.more}"]`);
  if (again) again.focus();
});

function coinsTable(s, coins) {
  return el('table', null,
    el('thead', null, el('tr', null, ['Coin', 'Graduated', 'Verdict', 'Why', 'Early buyers & creator', 'Liquidity', 'Market cap', 'After 1 h', 'After 24 h', ''].map((c, i) =>
      el('th', {class: i >= 5 && i <= 8 ? 'num' : null, text: c})))),
    el('tbody', null, coins.map((c) => {
      const took = c.launched ? ` · took ${age((new Date(c.graduated) - new Date(c.launched)) / 3.6e6)}` : '';
      const when = el('td', {class: 'small', text: `${age(hoursSince(c.graduated))} ago${took}`});
      if (!c.checked) {
        return el('tr', null, coinCell(c), when, el('td', {colspan: 7, class: 'muted small', text: `Checking soon (${s.rules.check_delay_min} minutes after graduating)`}), el('td', null, links(c.mint, null)));
      }
      const [level, label] = VERDICT[c.verdict];
      return el('tr', null, coinCell(c), when,
        el('td', null, el('span', {class: 'verdict'}, icon(level), label)),
        el('td', {class: 'small'}, c.reasons.length ? c.reasons.map((r) => el('div', {class: r.level === 'fail' ? 'reason-fail' : null, text: r.text})) : 'No red flags found'),
        earlyCell(c),
        el('td', {class: 'num', text: compact(c.liquidity)}), el('td', {class: 'num', text: compact(c.market_cap)}),
        changeCell(move(c, '1h')), changeCell(move(c, '24h')), el('td', null, links(c.mint, c.pair, c.x)));
    })));
}

function renderX(s) {
  if (!s.x_tracker.length) { mount('x-tracker', el('p', {class: 'empty', text: 'No X links yet. They show up as graduates are checked.'})); return; }
  mount('x-tracker', el('table', null,
    el('thead', null, el('tr', null, ['Linked on X', 'Coins linking it', 'Latest'].map((c) => el('th', {text: c})))),
    el('tbody', null, s.x_tracker.map((r) => el('tr', null,
      el('td', null, link(r.x.url, xText(r.x)), r.coins.length > 1 ? el('div', {class: 'small reason-fail', text: `shared by ${r.coins.length} coins`}) : null),
      el('td', {class: 'small'}, r.coins.flatMap((c, i) => [i ? ', ' : null,
        el('span', {class: 'verdict'}, icon(VERDICT[c.verdict] ? VERDICT[c.verdict][0] : 'info'), link(axiom(c.mint), c.symbol || c.mint.slice(0, 6)))])),
      el('td', {class: 'small', text: `${age(hoursSince(r.coins[0].graduated))} ago`}))))));
}

function renderScorecard(s) {
  const cell = (x) => el('td', {class: 'num'}, x.scored ? [el('span', {class: dir(x.median_pct, 1), text: pct(x.median_pct, 1)}),
    el('div', {class: 'small muted', text: `${x.dead_pct}% down 90%+ · ${x.scored} coins`})] : el('span', {class: 'muted', text: 'not yet'}));
  mount('scorecard', el('table', null,
    el('thead', null, el('tr', null, ['Verdict', 'Coins', 'Median after 1 h', 'Median after 24 h'].map((c, i) => el('th', {class: i ? 'num' : null, text: c})))),
    el('tbody', null, s.scorecard.map((r) => el('tr', null,
      el('td', null, el('span', {class: 'verdict'}, icon(VERDICT[r.verdict][0]), VERDICT[r.verdict][1])),
      numCell(r.coins), cell(r['1h']), cell(r['24h']))))));
}

function renderLaunches(s) {
  if (!s.launches.length) { mount('launches', el('p', {class: 'empty', text: 'Waiting for launches…'})); return; }
  mount('launches', el('table', null,
    el('thead', null, el('tr', null, ['Coin', 'Launched', 'Starting market cap', ''].map((c, i) => el('th', {class: i === 2 ? 'num' : null, text: c})))),
    el('tbody', null, s.launches.map((l) => el('tr', null, coinCell(l),
      el('td', {class: 'small', text: `${age(hoursSince(l.time))} ago`}),
      el('td', {class: 'num', text: `${l.market_cap_sol} SOL`}),
      el('td', null, el('div', {class: 'links small'}, link(axiom(l.mint), 'Axiom'), ' · ',
        link(`https://pump.fun/coin/${encodeURIComponent(l.mint)}`, 'pump.fun'), ' · ',
        link(`https://rugcheck.xyz/tokens/${encodeURIComponent(l.mint)}`, 'RugCheck'))))))));
}

async function loadScanner() {
  try {
    const s = await getJSON('/api/memecoins/scanner');
    renderFeed(s); renderCoins(s); renderX(s); renderScorecard(s); renderLaunches(s);
    $('updated').textContent = `Updated ${new Date().toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'})}`;
  } catch (e) {
    mount('feed', srow('critical', 'Could not load the scanner', e.message));
  }
}

async function loadAlpaca() {
  const coin = (s) => el('span', {class: 'ticker', text: s.replace('/USD', '')});
  try {
    const {rows} = await getJSON('/api/memecoins/alpaca');
    mount('watch-alpaca', el('table', null,
      el('thead', null, el('tr', null, ['Coin', 'Price', '24 h', '7 days', 'Last 7 days'].map((c, i) =>
        el('th', {class: i >= 1 && i <= 3 ? 'num' : null, text: c})))),
      el('tbody', null, rows.map((r) => r.error
        ? el('tr', null, el('td', null, coin(r.symbol)), el('td', {colspan: 4, class: 'muted', text: r.error}))
        : el('tr', null, el('td', null, coin(r.symbol)), el('td', {class: 'num', text: tiny(r.price)}),
            changeCell(r.change_24h), changeCell(r.change_7d), el('td', null, sparkline(r.spark, `${r.symbol}, last 7 days`)))))));
  } catch (e) {
    mount('watch-alpaca', el('p', {class: 'empty', text: 'Could not load Alpaca prices: ' + e.message}));
  }
}

loadScanner();
loadAlpaca();
setInterval(loadScanner, 30 * 1000);
setInterval(loadAlpaca, 5 * 60 * 1000);
