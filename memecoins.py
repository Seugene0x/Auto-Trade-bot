"""Watch-only memecoin scanner (Solana, pump.fun). It never trades.

It listens to PumpPortal's free feed of new pump.fun launches and graduations (a coin
graduates when its bonding curve fills and it moves to a trading pool). Most launches die
within minutes, so only graduates are checked, a few minutes after they graduate, against
the common rug-pull setups:

  fail     mint or freeze authority still on, a Token-2022 extension that can block, tax or
           move holders' tokens, a RugCheck 'danger' risk, under $5K of liquidity, or wallets
           that bought in the launch block still holding 20%+ of the supply
  risky    a RugCheck warning (top holders own too much, unlocked liquidity...), under $50K
           of liquidity, no RugCheck report to go on, a bundled launch (2+ wallets bought 10%+
           in the launch block), or an X account or post that other coins this week link too
  passes   none of those. The basic checks pass; that doesn't make a coin safe

Bundles: buys that land in the same block as the coin's creation were almost always sent
together with the creator's (a "bundle"), since nobody else sees the coin before that block.
Fast sniper bots can land there too, so it's a strong hint, not proof.

Each graduate's price is recorded when it's checked and again 1 hour and 24 hours later, so
the Memecoins page can show whether coins that pass actually do better than coins that fail.

Data: PumpPortal (launches, graduations), Solana's public RPC (authorities, Token-2022
extensions, the launch block's buys), RugCheck (risk report, liquidity lock, top holders),
the coin's metadata file (its X link), DexScreener (pool, price). All free and keyless.
The dashboard runs it in a background thread (start()).
"""
import ipaddress
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.parse import urljoin, urlparse

import requests

import network
from common import DATA_DIR

log = logging.getLogger('memecoins')

FEED = 'wss://pumpportal.fun/api/data'
RPC = 'https://api.mainnet-beta.solana.com'
UA = {'User-Agent': 'trading-bot-scanner/1.0'}
FILES_DIR = os.path.join(DATA_DIR, 'memecoin_data')
STATE_FILE = os.path.join(FILES_DIR, 'scanner.json')

CHECK_DELAY = timedelta(minutes=3)     # let RugCheck and DexScreener see the new pool first
GIVE_UP = timedelta(minutes=30)        # still no pool by then: it fails for lack of liquidity
CHECKPOINTS = {'1h': timedelta(hours=1), '24h': timedelta(hours=24)}
KEEP = timedelta(days=7)
KEEP_LAUNCHES = 40
REMEMBER_LAUNCHES = 20_000             # to look up a graduate's name and launch time
CHECKS_PER_PASS = 10
MIN_LIQUIDITY, THIN_LIQUIDITY = 5_000, 50_000
BUNDLE_PCT, BUNDLE_HELD_PCT = 10, 20   # launch-block wallets bought this much: risky; still hold this much: fail
SIGNATURE_PAGES = 50                   # walk back up to 50,000 transactions to find the launch block
SNIPER_BLOCKS = 4                      # the blocks right after the launch block (~1.6 s) count as snipers
SNIPER_HELD_PCT = 15                   # snipers still holding this much: risky
EARLY_TXS = 60                         # most launch and sniper transactions read per coin
FUNDED_WALLETS = 5                     # early wallets traced to whoever funded them, biggest buyers first
FUNDING_LOOKBACK = 4                   # transactions before a wallet's early buy searched for its top-up
FUNDING_BUDGET = 60                    # seconds per coin for that; when it's up or the RPC throttles, stop
SAME_FUNDER = 3                        # this many early wallets funded by one wallet: risky
SERIAL_LAUNCHES = 3                    # the creator launched this many other coins in a day: risky
WASH_TRADES, WASH_AVG_USD = 200, 5     # 200+ trades in an hour averaging under $5: faked volume
CREATOR_HELD_PCT = 5                   # the creator still holds this much: risky
INSIDER_PCT, INSIDER_FAIL_PCT = 10, 20 # wallets RugCheck links by transfers still hold this much: risky; this much: fail
OLD_POOL = timedelta(days=1)         # main pool opened this long before the "graduation": an old coin's extra pool
MINT = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}')    # base58: anything else never goes into a URL
X_URL = re.compile(r'https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/'
                   r'(?:i/communities/(\d{1,25})|([A-Za-z0-9_]{1,15})(?:/status/(\d{1,25}))?)/?(?:\?.*)?')
X_LABEL = {'account': 'X account', 'post': 'X post', 'community': 'X community'}

HARD_EXTENSIONS = {
    'permanentDelegate': 'a permanent delegate can move anyone\'s tokens',
    'transferHook': 'a transfer hook can block or tax sells',
    'nonTransferable': 'the token can\'t be transferred',
    'defaultAccountState': 'new holders can start out frozen',
    'pausable': 'transfers can be paused',
}
SOFT_EXTENSIONS = {'transferFeeConfig': 'a fee can be charged on every transfer'}

_lock = threading.Lock()
_state = {'launches': [], 'coins': {}, 'names': {},
          'feed': {'connected': False, 'since': None, 'last_message': None, 'launches_seen': 0, 'graduations_seen': 0}}
_started = False


def _iso(t):
    return t.isoformat(timespec='seconds')


# --- Feed ---------------------------------------------------------------------------

def on_message(msg, now):
    """Record a launch or a graduation from PumpPortal's feed; ignore anything else."""
    mint = msg.get('mint')
    if not isinstance(mint, str) or not MINT.fullmatch(mint):
        return
    with _lock:
        feed, names, coins = _state['feed'], _state['names'], _state['coins']
        feed['last_message'] = _iso(now)
        if msg.get('txType') == 'create':
            launch = {'mint': mint, 'name': str(msg.get('name') or '')[:40], 'symbol': str(msg.get('symbol') or '')[:20],
                      'time': _iso(now), 'market_cap_sol': round(float(msg.get('marketCapSol') or 0), 1)}
            _state['launches'] = [launch] + _state['launches'][:KEEP_LAUNCHES - 1]
            names[mint] = launch
            if len(names) > REMEMBER_LAUNCHES:
                names.pop(next(iter(names)))                     # the oldest
            feed['launches_seen'] += 1
        elif msg.get('txType') == 'migrate' and mint not in coins:
            seen = names.get(mint, {})
            coins[mint] = {'mint': mint, 'name': seen.get('name', ''), 'symbol': seen.get('symbol', ''),
                           'launched': seen.get('time'), 'graduated': _iso(now), 'checked': None}
            feed['graduations_seen'] += 1


# --- Checks ---------------------------------------------------------------------------

def rpc(method, params, patient=True):
    """One call to Solana's public RPC, waiting out its rate limit (HTTP 429) a few times, or
    with patient=False raising the 429 at once."""
    for wait in ((2, 5, 10) if patient else ()) + (None,):
        r = requests.post(RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
                          headers=UA, timeout=20)
        if r.status_code == 429 and wait:
            time.sleep(wait)
            continue
        r.raise_for_status()
        reply = r.json()
        if 'error' in reply:
            raise ValueError(f"{method}: {reply['error'].get('message')}")
        return reply['result']


def mint_info(mint):
    """The mint account as Solana's RPC parses it: authorities, supply, program and extensions."""
    value = rpc('getAccountInfo', [mint, {'encoding': 'jsonParsed'}])['value']
    info = value['data']['parsed']['info']
    return {'mint_authority': info.get('mintAuthority'), 'freeze_authority': info.get('freezeAuthority'),
            'extensions': [e.get('extension') for e in info.get('extensions', [])], 'program': value['owner'],
            'supply': int(info.get('supply') or 0)}


def _signatures(address, pages):
    """The oldest two pages of an address's transactions, or None if it has more than `pages`."""
    before, last_two = None, []
    for _ in range(pages):
        page = rpc('getSignaturesForAddress', [address, {'limit': 1000, **({'before': before} if before else {})}])
        if page:
            last_two = (last_two + [page])[-2:]                  # newest first: the last pages are the oldest
        if len(page) < 1000:
            return [s for p in last_two for s in p]
        before = page[-1]['signature']
    return None


def _tx(signature, patient=True):
    return rpc('getTransaction', [signature, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1}], patient)


def early_buys(mint):
    """{'bundle': {wallet: tokens}, 'snipers': {...}}: what every wallet that signed a buy got
    in the block the coin was created in, and in the SNIPER_BLOCKS after it. None if the launch
    is more than SIGNATURE_PAGES of transactions back."""
    sigs = _signatures(mint, SIGNATURE_PAGES)
    if not sigs:
        return None
    slot = min(s['slot'] for s in sigs)
    early = sorted((s for s in sigs if s['slot'] <= slot + SNIPER_BLOCKS and not s.get('err')),
                   key=lambda s: (s['slot'], s.get('transactionIndex', 0)))
    out = {'bundle': {}, 'snipers': {}, 'first_buy': {}}
    for s in early[:EARLY_TXS]:                                  # shortcut: busier launches are undercounted
        tx = _tx(s['signature'])
        signers = {k['pubkey'] for k in tx['transaction']['message']['accountKeys'] if k.get('signer')}
        held = lambda key: {b['owner']: int(b['uiTokenAmount']['amount']) for b in tx['meta'][key]
                            if b.get('mint') == mint and b.get('owner')}
        pre, buys = held('preTokenBalances'), out['bundle' if s['slot'] == slot else 'snipers']
        for owner, amount in held('postTokenBalances').items():
            if owner in signers and amount > pre.get(owner, 0):  # a buyer signs; the curve and pool can't
                buys[owner] = buys.get(owner, 0) + amount - pre.get(owner, 0)
                out['first_buy'].setdefault(owner, s['signature'])
    return out


def funder(wallet, buy):
    """Who last sent `wallet` SOL, in its early buy or the few transactions before it, or None.
    Bundlers top up their wallets from one wallet minutes before a launch, fresh or reused."""
    earlier = rpc('getSignaturesForAddress', [wallet, {'limit': FUNDING_LOOKBACK, 'before': buy}], patient=False)
    for sig in [buy] + [s['signature'] for s in earlier]:
        tx = _tx(sig, patient=False)
        inner = [i for group in tx['meta'].get('innerInstructions') or [] for i in group.get('instructions', [])]
        for i in tx['transaction']['message']['instructions'] + inner:
            info = i['parsed'].get('info') or {} if isinstance(i.get('parsed'), dict) else {}
            source = info.get('source')
            if (i.get('program') == 'system' and wallet in (info.get('destination'), info.get('newAccount'))
                    and isinstance(source, str) and source != wallet and MINT.fullmatch(source)):
                return source
    return None


def shared_funder(first_buy, bought):
    """The wallet that funded the most of the biggest early buyers ({wallet: its first buy},
    {wallet: tokens bought}): {'funder', 'wallets', 'traced', 'status'}. It never waits on the
    public RPC: when that throttles, or FUNDING_BUDGET runs out, it stops and says so in
    'status' ('checked', 'rate-limited' or 'out of time'). Wallets with 1,000+ transactions are
    skipped as funders: exchanges fund thousands of unrelated wallets."""
    deadline, funded, traced, status = time.monotonic() + FUNDING_BUDGET, {}, 0, 'checked'

    def throttled(e):
        return isinstance(e, requests.HTTPError) and network.status_code(e) == 429
    for w in sorted(first_buy, key=lambda w: -bought.get(w, 0))[:FUNDED_WALLETS]:
        if time.monotonic() > deadline:
            status = 'out of time'
            break
        try:
            f = funder(w, first_buy[w])
        except (requests.RequestException, KeyError, TypeError, ValueError) as e:
            if throttled(e):
                status = 'rate-limited'
                break
            log.warning(f'Funding of {w} unreadable: {e}')
            continue
        traced += 1
        if f:
            funded.setdefault(f, []).append(w)
    for f, group in sorted(funded.items(), key=lambda kv: -len(kv[1])):
        if len(group) < 2:
            break
        try:
            if len(rpc('getSignaturesForAddress', [f, {'limit': 1000}], patient=False)) < 1000:
                return {'funder': f, 'wallets': len(group), 'traced': traced, 'status': status}
        except (requests.RequestException, ValueError) as e:
            status = 'rate-limited' if throttled(e) else status
            continue
    return {'funder': None, 'wallets': 0, 'traced': traced, 'status': status}


def early_report(mint, supply, rug):
    """The launch block (bundle) and the blocks after it (snipers): how much each group bought,
    how much RugCheck's top holders show they still hold, and whether one wallet funded many
    of them. None if the launch couldn't be read."""
    try:
        buys = early_buys(mint)
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        log.warning(f'Launch block unreadable for {mint}: {e}')
        return None
    if buys is None or not supply:
        return None
    holders = {}
    for h in (rug or {}).get('topHolders') or []:
        holders[h.get('owner')] = holders.get(h.get('owner'), 0) + (h.get('pct') or 0)

    def group(wallets):
        return {'wallets': len(wallets), 'bought_pct': round(sum(wallets.values()) / supply * 100, 1),
                'held_pct': round(sum(holders.get(w, 0) for w in wallets), 1) if rug else None}   # top holders only
    bought = {w: buys['bundle'].get(w, 0) + buys['snipers'].get(w, 0) for w in buys['first_buy']}
    return {'bundle': dict(group(buys['bundle']), creator_bought=(rug or {}).get('creator') in buys['bundle']),
            'snipers': group(buys['snipers']), 'funding': shared_funder(buys['first_buy'], bought)}


def holdings(rug, supply):
    """What the creator and RugCheck's insider networks (wallets it links by transfers) still
    hold, in % of supply. None without a RugCheck report."""
    if rug is None or not supply:
        return None
    num = lambda v: v if isinstance(v, (int, float)) else 0
    nets = [n for n in rug.get('insiderNetworks') or [] if isinstance(n, dict)]
    return {'creator_pct': round(num(rug.get('creatorBalance')) / supply * 100, 1),
            'insiders_pct': round(sum(num(n.get('currentHolding')) for n in nets) / supply * 100, 1),
            'insider_wallets': sum(int(num(n.get('size'))) for n in nets)}


def creator_launches(rug, now):
    """The creator's other coins per RugCheck: how many in all, and in the day before `now`."""
    tokens = [t for t in (rug or {}).get('creatorTokens') or [] if isinstance(t, dict)]
    last_day = 0
    for t in tokens:
        try:
            when = datetime.fromisoformat(str(t.get('createdAt'))[:19]).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        last_day += timedelta(0) <= now - when <= timedelta(days=1)
    return {'other_coins': len(tokens), 'last_day': last_day} if rug else None


def volume(pool):
    """Trades in the pool's last hour and their average size, from DexScreener."""
    h1 = ((pool or {}).get('txns') or {}).get('h1') or {}
    trades = int(h1.get('buys') or 0) + int(h1.get('sells') or 0)
    usd = float(((pool or {}).get('volume') or {}).get('h1') or 0)
    return {'trades_1h': trades, 'avg_trade_usd': round(usd / trades, 2) if trades else None}


def rugcheck(mint):
    """RugCheck's free report (risks, score, liquidity lock, creator, top holders, metadata),
    or None if it's unavailable."""
    try:
        r = requests.get(f'https://api.rugcheck.xyz/v1/tokens/{mint}/report', headers=UA, timeout=20)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning(f'RugCheck unavailable for {mint}: {e}')
        return None


def _is_ip(host):
    try:
        ipaddress.ip_address(host.strip('[]'))
        return True
    except ValueError:
        return False


def metadata(uri):
    """The coin's metadata file, where pump.fun keeps its X link, or {} if it can't be read."""
    ipfs = re.fullmatch(r'https://[^/]+/ipfs/([A-Za-z0-9]{46,64})', uri or '')
    if ipfs:
        uri = f'https://gateway.pinata.cloud/ipfs/{ipfs[1]}'     # ipfs.io no longer answers scripts
    try:
        for _ in range(3):                                       # Arweave gateways redirect once
            host = urlparse(uri or '').hostname or ''
            if not (uri or '').startswith('https://') or not host or host == 'localhost' or _is_ip(host):
                return {}                                        # the creator picks this URL: public https only
            r = requests.get(uri, headers=UA, timeout=10, allow_redirects=False, stream=True)
            if not r.is_redirect:
                break
            uri = urljoin(uri, r.headers.get('location', ''))
        r.raise_for_status()
        data = json.loads(r.raw.read(65_536, decode_content=True))
        return data if isinstance(data, dict) else {}
    except (requests.RequestException, ValueError) as e:
        log.warning(f'Metadata unreadable ({host}): {e}')
        return {}


def x_link(url):
    """An X account, post or community from a coin's metadata, rebuilt as a clean x.com link."""
    m = X_URL.fullmatch(url.strip()) if isinstance(url, str) else None
    if not m:
        return None
    community, handle, post = m.groups()
    if community:
        return {'kind': 'community', 'key': f'community/{community}', 'handle': None,
                'url': f'https://x.com/i/communities/{community}'}
    if post:
        return {'kind': 'post', 'key': f'post/{post}', 'handle': handle, 'url': f'https://x.com/{handle}/status/{post}'}
    return {'kind': 'account', 'key': handle.lower(), 'handle': handle, 'url': f'https://x.com/{handle}'}


def pairs(mints):
    """{mint: its most liquid DexScreener pool} for up to 30 mints in one request."""
    r = requests.get(f"https://api.dexscreener.com/tokens/v1/solana/{','.join(mints[:30])}", headers=UA, timeout=15)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise ValueError(f'unexpected DexScreener reply: {str(data)[:100]}')
    best = {}
    for p in data:
        m = (p.get('baseToken') or {}).get('address')
        if m in mints and (p.get('liquidity') or {}).get('usd', 0) >= (best.get(m, {}).get('liquidity') or {}).get('usd', -1):
            best[m] = p
    return best


def _wallets(n):
    return f"{n} wallet{'s' if n != 1 else ''}"


def judge(info, rug, pool, facts=None):
    """Verdict and reasons from the sources. `facts` holds what check() worked out (bundle,
    snipers, funding, creator, holdings, volume, x, x_shared). Pure, so the tests can pin every rule."""
    facts = facts or {}
    hard, soft = [], []
    if info['mint_authority']:
        hard.append('mint authority still on: the creator can print more and dump it')
    if info['freeze_authority']:
        hard.append('freeze authority still on: your tokens can be frozen so you can\'t sell')
    hard += [HARD_EXTENSIONS[e] for e in info['extensions'] if e in HARD_EXTENSIONS]
    soft += [SOFT_EXTENSIONS[e] for e in info['extensions'] if e in SOFT_EXTENSIONS]
    if rug is None:
        soft.append('no RugCheck report to go on')
    else:
        for r in rug.get('risks') or []:
            if 'authority' in str(r.get('name', '')).lower():
                continue                                         # checked directly above
            text = f"RugCheck: {r.get('name')}" + (f" ({r['value']})" if r.get('value') else '')
            (hard if r.get('level') == 'danger' else soft if r.get('level') == 'warn' else []).append(text)
    liquidity = ((pool or {}).get('liquidity') or {}).get('usd') or 0
    if liquidity < MIN_LIQUIDITY:
        hard.append(f'only ${liquidity:,.0f} of liquidity: there\'s almost nothing to sell into')
    elif liquidity < THIN_LIQUIDITY:
        soft.append(f'thin liquidity (${liquidity:,.0f}): bots skim trades this small')
    bundle, snipers, funding = facts.get('bundle'), facts.get('snipers'), facts.get('funding')
    if bundle:
        if (bundle['held_pct'] or 0) >= BUNDLE_HELD_PCT:
            hard.append(f"{_wallets(bundle['wallets'])} that bought in the launch block still hold "
                        f"{bundle['held_pct']}%: they can dump it on you")
        elif bundle['wallets'] > bool(bundle.get('creator_bought')) and bundle['bought_pct'] >= BUNDLE_PCT:   # the creator's own buy alone isn't a bundle
            soft.append(f"bundled launch: {_wallets(bundle['wallets'])} bought {bundle['bought_pct']}% of the "
                        f"supply in the block it was created")
    if snipers and (snipers['held_pct'] or 0) >= SNIPER_HELD_PCT:
        soft.append(f"{_wallets(snipers['wallets'])} that sniped the first seconds still hold {snipers['held_pct']}%")
    if funding and funding['wallets'] >= SAME_FUNDER:
        soft.append(f"{funding['wallets']} of the earliest buyers were funded by the same wallet: one person posing as many")
    held = facts.get('holdings')
    insiders = held and f"{_wallets(held['insider_wallets'])} RugCheck links by transfers still hold {held['insiders_pct']}%"
    if held and held['insiders_pct'] >= INSIDER_FAIL_PCT:
        hard.append(f'{insiders}: they can dump it on you')
    elif held and held['insiders_pct'] >= INSIDER_PCT:
        soft.append(f'{insiders} of the supply')
    if held and held['creator_pct'] >= CREATOR_HELD_PCT:
        soft.append(f"the creator still holds {held['creator_pct']}%: most rugs are the creator selling")
    creator = facts.get('creator')
    if creator and creator['last_day'] >= SERIAL_LAUNCHES:
        soft.append(f"serial launcher: the creator launched {creator['last_day']} other coins in the last day")
    vol = facts.get('volume')
    if vol and vol['trades_1h'] >= WASH_TRADES and (vol['avg_trade_usd'] or 0) < WASH_AVG_USD:
        soft.append(f"faked volume? {vol['trades_1h']:,} trades in the last hour averaging ${vol['avg_trade_usd']}: "
                    f"bots trading with themselves to look busy")
    x, shared = facts.get('x'), facts.get('x_shared') or []
    if x and shared:
        soft.append(f"{len(shared)} other coin{'s' if len(shared) != 1 else ''} this week link the same "
                    f"{X_LABEL[x['kind']]} ({', '.join(shared[:3])}): a copycat or a recycled account")
    verdict = 'fail' if hard else 'risky' if soft else 'pass'
    return {'verdict': verdict, 'reasons': [{'level': 'fail', 'text': t} for t in hard] +
                                           [{'level': 'risky', 'text': t} for t in soft]}


def check(coin, pool, now, x_seen=None):
    """The fields to add to a graduate once it's checked. x_seen: {X link key: [symbols]} of
    coins already checked, to spot a link that other coins use too."""
    rug = rugcheck(coin['mint'])
    info = mint_info(coin['mint'])
    x = x_link(metadata(((rug or {}).get('tokenMeta') or {}).get('uri')).get('twitter'))
    facts = dict(early_report(coin['mint'], info.get('supply'), rug) or {'bundle': None, 'snipers': None, 'funding': None},
                 creator=creator_launches(rug, now), holdings=holdings(rug, info.get('supply')), volume=volume(pool), x=x)
    out = judge(info, rug, pool, dict(facts, x_shared=(x_seen or {}).get(x['key'], []) if x else []))
    out.update(facts)
    base = (pool or {}).get('baseToken') or {}
    pair = str((pool or {}).get('pairAddress'))
    locks = [(m.get('lp') or {}).get('lpLockedPct') for m in (rug or {}).get('markets') or []]
    out.update(checked=_iso(now), name=coin['name'] or str(base.get('name') or '')[:40],
               symbol=coin['symbol'] or str(base.get('symbol') or '')[:20],
               pair=pair if MINT.fullmatch(pair) else None, dex=str((pool or {}).get('dexId') or '')[:20] or None,
               liquidity=((pool or {}).get('liquidity') or {}).get('usd'), market_cap=(pool or {}).get('marketCap'),
               price_checked=float((pool or {}).get('priceUsd') or 0) or None,
               rugcheck_score=(rug or {}).get('score_normalised'),
               lp_locked_pct=max((p for p in locks if p is not None), default=None))
    return out


def alert(coin):
    """Post a coin that passed to the trading bot's Discord channel. Watch only: never a trade."""
    url = os.getenv('DISCORD_WEBHOOK_URL')
    if not url:
        return
    early = coin.get('bundle') or {}
    fields = {'Liquidity': f"${coin.get('liquidity') or 0:,.0f}", 'Market cap': f"${coin.get('market_cap') or 0:,.0f}",
              'Launch block': f"{early.get('bought_pct')}% · {_wallets(early.get('wallets') or 0)}" if early else 'not traced',
              'Links': f"[Axiom](https://axiom.trade/token/{coin['mint']}?chain=sol) · "
                       f"[RugCheck](https://rugcheck.xyz/tokens/{coin['mint']})" +
                       (f" · [{X_LABEL[coin['x']['kind']]}]({coin['x']['url']})" if coin.get('x') else '')}
    embed = {'embeds': [{'title': f"Memecoin passed the checks: {coin.get('symbol') or coin['mint'][:6]}",
                         'description': 'Passing rules out coins rigged from the start. It is not a reason to buy.',
                         'color': 0xA371F7, 'fields': [{'name': k, 'value': v, 'inline': k != 'Links'} for k, v in fields.items()]}]}
    try:
        requests.post(url, json=embed, timeout=5).raise_for_status()
    except requests.RequestException as e:
        log.warning(f'Discord alert failed: {network.describe(e)}')   # never the URL


def scan_pass(now):
    """Check graduates that are due, record 1-hour and 24-hour prices, drop week-old coins."""
    with _lock:
        coins = dict(_state['coins'])
    due = [c for c in coins.values() if not c['checked']
           and now - datetime.fromisoformat(c['graduated']) >= CHECK_DELAY][:CHECKS_PER_PASS]
    updates, x_seen = {}, {}
    for c in coins.values():
        if c.get('x'):
            x_seen.setdefault(c['x']['key'], []).append(c.get('symbol') or c['mint'][:6])
    if due:
        try:
            pools = pairs([c['mint'] for c in due])
        except (requests.RequestException, ValueError) as e:
            log.warning(f'DexScreener unavailable, checking next pass: {e}')
            pools, due = {}, []
        for c in due:
            pool = pools.get(c['mint'])
            # shortcut: DexScreener names only the main pool, so an old coin whose new pool becomes the main one slips through
            opened = (pool or {}).get('pairCreatedAt')
            if isinstance(opened, (int, float)) and datetime.fromisoformat(c['graduated']) - \
                    datetime.fromtimestamp(opened / 1000, timezone.utc) > OLD_POOL:
                log.info(f"{c['mint']} has traded since {datetime.fromtimestamp(opened / 1000, timezone.utc):%b %d}: "
                         f"an old coin opening another pool, not a graduate")
                with _lock:
                    _state['coins'].pop(c['mint'], None)
                continue
            if pool is None and now - datetime.fromisoformat(c['graduated']) < GIVE_UP:
                continue                                         # no pool listed yet
            try:
                fields = check(c, pool, now, x_seen)
            except (requests.RequestException, KeyError, TypeError, ValueError) as e:
                log.warning(f"Couldn't check {c['mint']} yet: {e}")
                continue
            with _lock:                                          # a check takes a minute: show each as it lands
                if c['mint'] in _state['coins']:
                    _state['coins'][c['mint']].update(fields)
            save()
            if fields.get('x'):
                x_seen.setdefault(fields['x']['key'], []).append(fields['symbol'] or c['mint'][:6])
            if fields['verdict'] == 'pass':
                alert(dict(c, **fields))
    for label, after in CHECKPOINTS.items():
        need = [m for m, c in coins.items() if c['checked'] and f'price_{label}' not in c and c.get('price_checked')
                and now - datetime.fromisoformat(c['checked']) >= after][:30]
        if need:
            try:
                pools = pairs(need)
            except (requests.RequestException, ValueError) as e:
                log.warning(f'DexScreener unavailable for {label} prices: {e}')
                continue
            for m in need:                                       # no pool any more: it's gone, worth 0
                updates.setdefault(m, {})[f'price_{label}'] = float(pools[m].get('priceUsd') or 0) if m in pools else 0.0
    with _lock:
        for m, fields in updates.items():
            if m in _state['coins']:
                _state['coins'][m].update(fields)
        for m in [m for m, c in _state['coins'].items() if now - datetime.fromisoformat(c['graduated']) > KEEP]:
            del _state['coins'][m]
    save()


def scorecard(coins):
    """How each verdict's coins did after their check: median change and the share that died.
    Coins under MIN_LIQUIDITY at the check aren't scored: most were already dead and can't fall further."""
    rows = []
    for verdict in ('pass', 'risky', 'fail'):
        group = [c for c in coins if c.get('verdict') == verdict]
        row = {'verdict': verdict, 'coins': len(group)}
        for label in CHECKPOINTS:
            moves = [c[f'price_{label}'] / c['price_checked'] - 1 for c in group
                     if c.get(f'price_{label}') is not None and c.get('price_checked')
                     and (c.get('liquidity') or 0) >= MIN_LIQUIDITY]
            row[label] = {'scored': len(moves), 'median_pct': round(median(moves) * 100, 1) if moves else None,
                          'dead_pct': round(sum(m <= -0.9 for m in moves) / len(moves) * 100) if moves else None}
        rows.append(row)
    return rows


# --- State and the background thread ------------------------------------------------

def save():
    os.makedirs(FILES_DIR, exist_ok=True)
    with _lock:
        data = json.dumps({'launches': _state['launches'], 'coins': _state['coins']})
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)


def load():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    with _lock:
        _state['launches'], _state['coins'] = data.get('launches', []), data.get('coins', {})


def x_tracker(coins):
    """Every X account, post and community this week's graduates link, most-shared first."""
    links = {}
    for c in coins:                                              # newest first
        if c.get('x'):
            row = links.setdefault(c['x']['key'], {'x': c['x'], 'coins': []})
            row['coins'].append({k: c.get(k) for k in ('mint', 'symbol', 'verdict', 'graduated')})
    return sorted(links.values(), key=lambda r: -len(r['coins']))  # stable: ties stay newest first


def snapshot():
    with _lock:
        coins = sorted((dict(c) for c in _state['coins'].values()), key=lambda c: c['graduated'], reverse=True)
        tracker = x_tracker(coins)
        shared = {r['x']['key']: len(r['coins']) - 1 for r in tracker}
        for c in coins:
            c['x_shared'] = shared.get((c.get('x') or {}).get('key'), 0)
        return {'feed': dict(_state['feed']), 'launches': list(_state['launches']), 'coins': coins,
                'scorecard': scorecard(coins), 'x_tracker': tracker,
                'rules': {'min_liquidity': MIN_LIQUIDITY, 'thin_liquidity': THIN_LIQUIDITY,
                          'check_delay_min': CHECK_DELAY.seconds // 60}}


def listen_forever():
    """Keep PumpPortal's feed connected. Checks run in their own thread (scan_forever): they
    take a minute each, and the feed must keep reading meanwhile or graduations are missed."""
    from websockets.sync.client import connect
    backoff = 5
    while True:
        try:
            with connect(FEED, open_timeout=15, user_agent_header=UA['User-Agent']) as ws:
                ws.send(json.dumps({'method': 'subscribeNewToken'}))
                ws.send(json.dumps({'method': 'subscribeMigration'}))
                with _lock:
                    _state['feed'].update(connected=True, since=_iso(datetime.now(timezone.utc)))
                backoff = 5
                while True:
                    try:
                        on_message(json.loads(ws.recv(timeout=5)), datetime.now(timezone.utc))
                    except (TimeoutError, ValueError, AttributeError):
                        pass                                     # quiet feed, or a message that isn't a coin
        except Exception as e:
            with _lock:
                _state['feed']['connected'] = False
            log.warning(f'Memecoin feed dropped ({e}); reconnecting in {backoff}s')
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


def scan_forever():
    while True:
        try:
            scan_pass(datetime.now(timezone.utc))
        except Exception as e:                                   # one bad pass mustn't stop the scanner
            log.warning(f'Memecoin scan pass failed: {e}')
        time.sleep(60)


def start():
    """Run the scanner in background threads (once per process)."""
    global _started
    if not _started:
        _started = True
        load()
        threading.Thread(target=listen_forever, name='memecoin-feed', daemon=True).start()
        threading.Thread(target=scan_forever, name='memecoin-scanner', daemon=True).start()
