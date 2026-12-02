"""The memecoin scanner and its page: every verdict rule, the feed, check timing, the 1- and
24-hour prices and the scorecard. No network: every data source is stubbed."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
import requests

import crypto_bot as cb
import dashboard
import memecoins as mc

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
MINT, OTHER = 'Bi7jvVurRrnQ5Ca9pgPUQzELcpS4mkM4skLcwie9pump', '22kTZpQYMe4NcdsTwE3JJoqGXdWRGiRRVidfiDFopump'
CLEAN = {'mint_authority': None, 'freeze_authority': None, 'extensions': ['metadataPointer'], 'program': 'Token-2022',
         'supply': 1000}


def pool(liquidity=80_000, price='0.002', mint=MINT):
    return {'baseToken': {'address': mint, 'symbol': 'FLOKI', 'name': 'Floki'}, 'pairAddress': OTHER,
            'dexId': 'pumpswap', 'liquidity': {'usd': liquidity}, 'priceUsd': price, 'marketCap': 2_000_000}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, '_state', {'launches': [], 'coins': {}, 'names': {},
                                       'feed': {'connected': True, 'since': None, 'last_message': None,
                                                'launches_seen': 0, 'graduations_seen': 0}})
    monkeypatch.setattr(mc, 'FILES_DIR', str(tmp_path))
    monkeypatch.setattr(mc, 'STATE_FILE', str(tmp_path / 'scanner.json'))
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)                     # never post to the real channel


# --- Verdicts ---------------------------------------------------------------------------

def verdict(info=CLEAN, rug=None, liquidity=80_000):
    return mc.judge(info, {'risks': []} if rug is None else rug, pool(liquidity))


def test_a_clean_coin_passes_the_basic_checks():
    assert verdict() == {'verdict': 'pass', 'reasons': []}


@pytest.mark.parametrize('info, why', [
    (dict(CLEAN, mint_authority='Creator1'), 'mint authority'),
    (dict(CLEAN, freeze_authority='Creator1'), 'freeze authority'),
    (dict(CLEAN, extensions=['permanentDelegate']), 'permanent delegate'),
    (dict(CLEAN, extensions=['transferHook']), 'transfer hook'),
])
def test_rigged_tokens_fail(info, why):
    v = verdict(info)
    assert v['verdict'] == 'fail' and why in v['reasons'][0]['text']


def test_rugcheck_dangers_fail_warnings_are_risky_and_its_authority_checks_are_not_repeated():
    rug = {'risks': [{'name': 'Single holder ownership', 'level': 'danger', 'value': '61%'},
                     {'name': 'Top 10 holders high ownership', 'level': 'warn'},
                     {'name': 'Freeze Authority still enabled', 'level': 'danger'}]}
    v = verdict(rug=rug)
    assert v['verdict'] == 'fail'
    assert [r['text'] for r in v['reasons']] == ['RugCheck: Single holder ownership (61%)',
                                                 'RugCheck: Top 10 holders high ownership']
    assert verdict(rug={'risks': [{'name': 'Mutable metadata', 'level': 'warn'}]})['verdict'] == 'risky'


def test_liquidity_and_missing_reports():
    assert verdict(liquidity=3_000)['verdict'] == 'fail'
    assert verdict(liquidity=20_000)['verdict'] == 'risky'
    assert mc.judge(CLEAN, None, pool())['verdict'] == 'risky'                  # no RugCheck report
    assert mc.judge(dict(CLEAN, extensions=['transferFeeConfig']), {'risks': []}, pool())['verdict'] == 'risky'


def judged(**facts):
    return mc.judge(CLEAN, {'risks': []}, pool(), facts)


def group(wallets, bought, held):
    return {'wallets': wallets, 'bought_pct': bought, 'held_pct': held}


def held(creator=0, insiders=0, wallets=0):
    return {'creator_pct': creator, 'insiders_pct': insiders, 'insider_wallets': wallets}


def test_bundled_launches_are_risky_and_fail_while_the_bundle_still_holds():
    assert judged(bundle=dict(group(1, 15, 0), creator_bought=True))['verdict'] == 'pass'   # the creator's own buy isn't a bundle
    v = judged(bundle=dict(group(1, 38.8, 0), creator_bought=False))              # one other wallet is
    assert v['verdict'] == 'risky' and v['reasons'][0]['text'].startswith('bundled launch: 1 wallet bought 38.8%')
    assert judged(bundle=group(4, 9, 0))['verdict'] == 'pass'
    v = judged(bundle=group(4, 30, 5))
    assert v['verdict'] == 'risky' and v['reasons'][0]['text'].startswith('bundled launch: 4 wallets bought 30%')
    v = judged(bundle=group(4, 30, 22))
    assert v['verdict'] == 'fail' and 'still hold 22%' in v['reasons'][0]['text']
    assert judged(bundle=None)['verdict'] == 'pass'                               # launch block not traced


@pytest.mark.parametrize('facts, why', [
    ({'snipers': group(9, 40, 16)}, '9 wallets that sniped the first seconds still hold 16%'),
    ({'funding': {'funder': OTHER, 'wallets': 3, 'traced': 10}}, '3 of the earliest buyers were funded by the same wallet'),
    ({'creator': {'other_coins': 43, 'last_day': 5}}, 'the creator launched 5 other coins in the last day'),
    ({'volume': {'trades_1h': 14_638, 'avg_trade_usd': 1.04}}, '14,638 trades in the last hour averaging $1.04'),
    ({'holdings': held(creator=6.0)}, 'the creator still holds 6.0%'),
    ({'holdings': held(insiders=12.5, wallets=9)}, '9 wallets RugCheck links by transfers still hold 12.5% of the supply'),
])
def test_snipers_one_funder_serial_creators_and_faked_volume_are_risky(facts, why):
    v = judged(**facts)
    assert v['verdict'] == 'risky' and why in v['reasons'][0]['text']


@pytest.mark.parametrize('facts', [
    {'snipers': group(9, 40, 14)}, {'funding': {'funder': OTHER, 'wallets': 2, 'traced': 10}},
    {'creator': {'other_coins': 43, 'last_day': 2}}, {'volume': {'trades_1h': 150, 'avg_trade_usd': 1.0}},
    {'volume': {'trades_1h': 5_000, 'avg_trade_usd': 40.0}}, {'volume': {'trades_1h': 0, 'avg_trade_usd': None}},
    {'holdings': held(creator=4.9, insiders=9.8, wallets=5)}, {'holdings': None},
])
def test_below_the_thresholds_nothing_is_flagged(facts):
    assert judged(**facts)['verdict'] == 'pass'


def test_insiders_still_holding_20_percent_fail():
    v = judged(holdings=held(insiders=79.6, wallets=12))
    assert v['verdict'] == 'fail' and v['reasons'][0]['text'] == \
        '12 wallets RugCheck links by transfers still hold 79.6%: they can dump it on you'


def test_creator_and_insider_holdings_are_read_from_rugcheck():
    rug = {'creatorBalance': 50_000, 'insiderNetworks': [{'size': 4, 'currentHolding': 120_000},
                                                         {'size': 5, 'currentHolding': 'junk'}, 'junk']}
    assert mc.holdings(rug, 1_000_000) == {'creator_pct': 5.0, 'insiders_pct': 12.0, 'insider_wallets': 9}
    assert mc.holdings({}, 1_000_000) == {'creator_pct': 0.0, 'insiders_pct': 0.0, 'insider_wallets': 0}
    assert mc.holdings(None, 1_000_000) is None and mc.holdings(rug, 0) is None


def test_the_scorecard_skips_coins_already_dead_at_the_check():
    alive = {'verdict': 'fail', 'liquidity': 9_000, 'price_checked': 1.0, 'price_1h': 0.05}
    dead = {'verdict': 'fail', 'liquidity': 40, 'price_checked': 1.0, 'price_1h': 1.0}
    fail = {r['verdict']: r for r in mc.scorecard([alive, dead])}['fail']
    assert fail['coins'] == 2 and fail['1h'] == {'scored': 1, 'median_pct': -95.0, 'dead_pct': 100}


# --- Early buyers -------------------------------------------------------------------------

def fake_chain(monkeypatch, pages, txs):
    """Solana's RPC answering signature pages by their `before` cursor, and transactions by id."""
    monkeypatch.setattr(mc, 'rpc', lambda method, params, patient=True: pages[params[1].get('before')]
                        if method == 'getSignaturesForAddress' else txs[params[0]])


def tx(signers, pre, post):
    balances = lambda held: [{'mint': MINT, 'owner': o, 'uiTokenAmount': {'amount': str(a)}} for o, a in held.items()]
    keys = [{'pubkey': s, 'signer': True} for s in signers] + [{'pubkey': 'Curve', 'signer': False}]
    return {'transaction': {'message': {'accountKeys': keys}},
            'meta': {'preTokenBalances': balances(pre), 'postTokenBalances': balances(post)}}


NEWER = [{'signature': f'n{i}', 'slot': 900} for i in range(1000)]


def test_early_buys_split_the_launch_block_from_the_snipers_after_it(monkeypatch):
    launch = [{'signature': 'too-late', 'slot': 105}, {'signature': 'snipe', 'slot': 103},
              {'signature': 'buy', 'slot': 100}, {'signature': 'failed', 'slot': 100, 'err': {'code': 1}},
              {'signature': 'create', 'slot': 100}]
    fake_chain(monkeypatch, {None: NEWER, 'n999': launch},                       # 'failed' and 'too-late' never fetched
               {'create': tx(['Dev', 'Alt1'], {}, {'Curve': 800, 'Dev': 120, 'Alt1': 80}),
                'buy': tx(['Alt2'], {'Curve': 800}, {'Curve': 700, 'Alt2': 100}),
                'snipe': tx(['Bot'], {'Curve': 700}, {'Curve': 650, 'Bot': 50})})
    assert mc.early_buys(MINT) == {'bundle': {'Dev': 120, 'Alt1': 80, 'Alt2': 100}, 'snipers': {'Bot': 50},
                                   'first_buy': {'Dev': 'create', 'Alt1': 'create', 'Alt2': 'buy', 'Bot': 'snipe'}}

    funders = {'Alt1': 'Boss', 'Alt2': 'Boss', 'Bot': 'Boss', 'Dev': None}
    traced = []
    monkeypatch.setattr(mc, 'funder', lambda w, buy: traced.append((w, buy)) or funders[w])
    fake_chain(monkeypatch, {None: NEWER[:5], 'n999': launch}, {})            # 'Boss' has 5 transactions: not an exchange
    monkeypatch.setattr(mc, 'early_buys', lambda mint: {'bundle': {'Dev': 120, 'Alt1': 80, 'Alt2': 100},
                                                        'snipers': {'Bot': 50, 'Dev': 1},
                                                        'first_buy': {'Dev': 'c', 'Alt1': 'c', 'Alt2': 'b', 'Bot': 's'}})
    rug = {'creator': 'Dev', 'topHolders': [{'owner': 'Dev', 'pct': 12.0}, {'owner': 'Alt2', 'pct': 5.0},
                                            {'owner': 'Curve', 'pct': 40.0}]}
    assert mc.early_report(MINT, 1000, rug) == {
        'bundle': {'wallets': 3, 'bought_pct': 30.0, 'held_pct': 17.0, 'creator_bought': True},
        'snipers': {'wallets': 2, 'bought_pct': 5.1, 'held_pct': 12.0},
        'funding': {'funder': 'Boss', 'wallets': 3, 'traced': 4, 'status': 'checked'}}
    assert traced == [('Dev', 'c'), ('Alt2', 'b'), ('Alt1', 'c'), ('Bot', 's')]  # biggest buyers first, once each
    assert mc.early_report(MINT, 1000, None)['bundle']['held_pct'] is None


def test_a_launch_too_far_back_is_not_traced(monkeypatch):
    monkeypatch.setattr(mc, 'SIGNATURE_PAGES', 2)
    fake_chain(monkeypatch, {None: NEWER, 'n999': NEWER}, {})
    assert mc.early_buys(MINT) is None and mc.early_report(MINT, 1000, {}) is None


def test_an_exchange_funding_many_wallets_is_not_one_person(monkeypatch):
    monkeypatch.setattr(mc, 'funder', lambda w, buy: 'Exchange')
    fake_chain(monkeypatch, {None: NEWER}, {})                                  # 1,000+ transactions
    assert mc.shared_funder({'A': 's1', 'B': 's2', 'C': 's3'}, {}) == {'funder': None, 'wallets': 0, 'traced': 3,
                                                                       'status': 'checked'}


def test_the_funder_trace_is_capped_and_never_waits_on_a_throttled_rpc(monkeypatch):
    first_buy = {f'W{i}': f's{i}' for i in range(9)}
    bought = {f'W{i}': i for i in range(9)}
    traced = []
    monkeypatch.setattr(mc, 'funder', lambda w, buy: traced.append(w) or None)
    assert mc.shared_funder(first_buy, bought)['traced'] == 5 and traced == ['W8', 'W7', 'W6', 'W5', 'W4']

    throttled = requests.HTTPError(response=type('R', (), {'status_code': 429})())
    monkeypatch.setattr(mc, 'funder', lambda w, buy: (_ for _ in ()).throw(throttled))
    assert mc.shared_funder(first_buy, bought) == {'funder': None, 'wallets': 0, 'traced': 0, 'status': 'rate-limited'}
    monkeypatch.setattr(mc, 'FUNDING_BUDGET', -1)
    assert mc.shared_funder(first_buy, bought)['status'] == 'out of time'

    waits = []                                                                   # funder's own calls don't wait on a 429
    monkeypatch.setattr(mc.time, 'sleep', waits.append)
    monkeypatch.setattr(mc.requests, 'post', lambda *a, **kw: type('R', (), {'status_code': 429, 'raise_for_status': lambda self: (_ for _ in ()).throw(throttled)})())
    with pytest.raises(requests.HTTPError):
        mc.rpc('getTransaction', [], patient=False)
    assert waits == []


def test_a_wallet_is_traced_to_whoever_topped_it_up_before_its_buy(monkeypatch):
    spend = {'transaction': {'message': {'instructions': [
        {'program': 'compute-budget', 'parsed': 'x'},
        {'program': 'system', 'parsed': {'type': 'transfer', 'info': {'source': 'Wallet', 'destination': 'Curve'}}}]}},
             'meta': {}}
    topup = {'transaction': {'message': {'instructions': []}}, 'meta': {'innerInstructions': [{'instructions': [
        {'program': 'system', 'parsed': {'type': 'transfer', 'info': {'source': OTHER, 'destination': 'Wallet'}}}]}]}}
    fake_chain(monkeypatch, {'buy': [{'signature': 'swap'}, {'signature': 'topup'}]},
               {'buy': spend, 'swap': spend, 'topup': topup})
    assert mc.funder('Wallet', 'buy') == OTHER
    fake_chain(monkeypatch, {'buy': []}, {'buy': spend})                         # paid with its own SOL
    assert mc.funder('Wallet', 'buy') is None


def test_the_creators_other_launches_are_counted_by_day():
    rug = {'creatorTokens': [{'mint': 'a', 'createdAt': '2026-12-02T07:52:24.13423181Z'},
                             {'mint': 'b', 'createdAt': '2026-12-01T13:00:00Z'},
                             {'mint': 'c', 'createdAt': '2026-11-11T10:08:25Z'},
                             {'mint': 'd', 'createdAt': 'garbage'}]}
    assert mc.creator_launches(rug, NOW) == {'other_coins': 4, 'last_day': 2}
    assert mc.creator_launches({'creatorTokens': None}, NOW) == {'other_coins': 0, 'last_day': 0}
    assert mc.creator_launches(None, NOW) is None


def test_volume_is_read_from_the_pools_last_hour():
    p = dict(pool(), txns={'h1': {'buys': 7307, 'sells': 7331}}, volume={'h1': 15234.05})
    assert mc.volume(p) == {'trades_1h': 14_638, 'avg_trade_usd': 1.04}
    assert mc.volume(None) == {'trades_1h': 0, 'avg_trade_usd': None}


def test_rpc_waits_out_rate_limits_and_raises_its_errors(monkeypatch):
    replies = iter([(429, {}), (200, {'result': 7}), (200, {'error': {'message': 'nope'}})])

    class Reply:
        def __init__(self, code, body):
            self.status_code, self.body = code, body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    monkeypatch.setattr(mc.requests, 'post', lambda *a, **kw: Reply(*next(replies)))
    monkeypatch.setattr(mc.time, 'sleep', lambda s: None)
    assert mc.rpc('getSlot', []) == 7
    with pytest.raises(ValueError, match='nope'):
        mc.rpc('getSlot', [])


# --- X links ------------------------------------------------------------------------------

@pytest.mark.parametrize('url, kind, key, clean', [
    ('https://x.com/Kenzkxz/status/2128022571425701994', 'post', 'post/2128022571425701994',
     'https://x.com/Kenzkxz/status/2128022571425701994'),
    ('https://twitter.com/SomeCoin?s=20', 'account', 'somecoin', 'https://x.com/SomeCoin'),
    ('https://x.com/i/communities/1900000000000000001/', 'community', 'community/1900000000000000001',
     'https://x.com/i/communities/1900000000000000001'),
])
def test_x_links_are_read_and_rebuilt_clean(url, kind, key, clean):
    x = mc.x_link(url)
    assert (x['kind'], x['key'], x['url']) == (kind, key, clean)


@pytest.mark.parametrize('junk', ['', None, 42, 'javascript:alert(1)', 'https://evil.io/x.com/a',
                                  'https://x.com.evil.io/a', 'https://x.com/a/b/c'])
def test_junk_x_links_are_ignored(junk):
    assert mc.x_link(junk) is None


def test_metadata_is_fetched_only_from_public_https_and_ipfs_through_a_gateway(monkeypatch):
    fetched = []

    class Reply:
        is_redirect, headers = False, {}

        class raw:
            read = staticmethod(lambda n, decode_content=False: b'{"twitter": "https://x.com/coin"}')

        def raise_for_status(self):
            pass

    class Redirect(Reply):
        is_redirect = True

        def __init__(self, to):
            self.headers = {'location': to}

    hops = {'https://arweave.example/abc': Redirect('https://sub.arweave.example/abc'),
            'https://sneaky.example/m.json': Redirect('http://127.0.0.1:5001/api/crypto/account')}
    monkeypatch.setattr(mc.requests, 'get', lambda url, **kw: fetched.append(url) or hops.get(url, Reply()))
    for bad in (None, 'http://example.com/m.json', 'https://127.0.0.1/m.json', 'https://[::1]/m.json',
                'https://localhost/m.json', 'file:///etc/passwd'):
        assert mc.metadata(bad) == {}
    assert fetched == []
    cid = 'QmVqV97mqfYmb9rcCdHJBnQ7i2b8A7LRjPz3jcn7TJcBmC'
    assert mc.metadata(f'https://ipfs.io/ipfs/{cid}') == {'twitter': 'https://x.com/coin'}
    assert fetched == [f'https://gateway.pinata.cloud/ipfs/{cid}']
    assert mc.metadata('https://arweave.example/abc') == {'twitter': 'https://x.com/coin'}   # redirect followed
    assert mc.metadata('https://sneaky.example/m.json') == {}                                 # ...but not to this Mac
    assert fetched[-1] == 'https://sneaky.example/m.json'


# --- The feed ---------------------------------------------------------------------------

def test_launches_and_graduations_are_recorded_and_junk_ignored():
    mc.on_message({'txType': 'create', 'mint': MINT, 'name': 'Floki', 'symbol': 'FLOKI', 'marketCapSol': 27.96}, NOW)
    mc.on_message({'txType': 'migrate', 'mint': MINT, 'pool': 'pump-amm'}, NOW + timedelta(minutes=40))
    mc.on_message({'txType': 'migrate', 'mint': MINT, 'pool': 'pump-amm'}, NOW + timedelta(minutes=50))   # once only
    mc.on_message({'txType': 'create', 'mint': 'not a mint/../x', 'name': 'evil'}, NOW)
    mc.on_message({'message': 'Subscribed to migration events.'}, NOW)
    s = mc.snapshot()
    assert [l['symbol'] for l in s['launches']] == ['FLOKI'] and s['launches'][0]['market_cap_sol'] == 28.0
    (coin,) = s['coins']
    assert coin['symbol'] == 'FLOKI' and coin['launched'] == NOW.isoformat(timespec='seconds') and not coin['checked']
    assert s['feed']['launches_seen'] == 1 and s['feed']['graduations_seen'] == 1


# --- Scan passes --------------------------------------------------------------------------

def stub_sources(monkeypatch, prices, rug=None):
    """DexScreener answers from `prices` ({mint: price, or absent for no pool}); RPC and RugCheck are clean."""
    monkeypatch.setattr(mc, 'pairs', lambda mints: {m: pool(price=str(prices[m]), mint=m) for m in mints if m in prices})
    monkeypatch.setattr(mc, 'mint_info', lambda mint: CLEAN)
    monkeypatch.setattr(mc, 'rugcheck', lambda mint: {'risks': [], 'score_normalised': 1, 'markets': [{'lp': {'lpLockedPct': 100}}]}
                        if rug is None else rug)
    monkeypatch.setattr(mc, 'early_buys', lambda mint: {'bundle': {}, 'snipers': {}, 'first_buy': {}})
    monkeypatch.setattr(mc, 'metadata', lambda uri: {})


def test_a_graduate_is_checked_after_the_delay_then_priced_at_1_and_24_hours(monkeypatch):
    prices = {MINT: 0.002}
    stub_sources(monkeypatch, prices)
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=1))
    assert not mc.snapshot()['coins'][0]['checked']                              # too soon
    mc.scan_pass(NOW + timedelta(minutes=4))
    c = mc.snapshot()['coins'][0]
    assert c['verdict'] == 'pass' and c['price_checked'] == 0.002 and c['pair'] == OTHER and c['lp_locked_pct'] == 100
    prices[MINT] = 0.003
    mc.scan_pass(NOW + timedelta(minutes=4, hours=1))
    del prices[MINT]                                                             # the pool is gone
    mc.scan_pass(NOW + timedelta(minutes=4, hours=24))
    c = mc.snapshot()['coins'][0]
    assert c['price_1h'] == 0.003 and c['price_24h'] == 0.0
    card = {r['verdict']: r for r in mc.snapshot()['scorecard']}
    assert card['pass']['1h']['median_pct'] == 50.0 and card['pass']['24h']['dead_pct'] == 100
    mc.scan_pass(NOW + timedelta(days=8))
    assert mc.snapshot()['coins'] == []                                          # a week later it's dropped


@pytest.mark.parametrize('pool_age, kept', [(timedelta(days=52), False), (timedelta(minutes=1), True)])
def test_an_old_coin_opening_another_pool_isnt_a_graduate(monkeypatch, pool_age, kept):
    stub_sources(monkeypatch, {MINT: 0.002})
    main = dict(pool(), pairCreatedAt=int((NOW - pool_age).timestamp() * 1000))
    monkeypatch.setattr(mc, 'pairs', lambda mints: {MINT: main})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=4))
    assert [c['checked'] is not None for c in mc.snapshot()['coins']] == ([True] if kept else [])


def test_no_pool_yet_is_retried_and_after_30_minutes_fails(monkeypatch):
    stub_sources(monkeypatch, {})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=10))
    assert not mc.snapshot()['coins'][0]['checked']
    mc.scan_pass(NOW + timedelta(minutes=31))
    c = mc.snapshot()['coins'][0]
    assert c['verdict'] == 'fail' and 'liquidity' in c['reasons'][0]['text'] and c['price_checked'] is None


def test_coins_linking_the_same_x_post_are_flagged_and_tracked(monkeypatch):
    stub_sources(monkeypatch, {MINT: 0.002, OTHER: 0.001})
    monkeypatch.setattr(mc, 'metadata', lambda uri: {'twitter': 'https://x.com/news/status/123'})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=4))
    mc.on_message({'txType': 'migrate', 'mint': OTHER}, NOW + timedelta(minutes=5))
    mc.scan_pass(NOW + timedelta(minutes=9))
    s = mc.snapshot()
    newer, older = s['coins']
    assert older['verdict'] == 'pass' and older['bundle'] == {'wallets': 0, 'bought_pct': 0.0, 'held_pct': 0,
                                                              'creator_bought': False}
    assert newer['verdict'] == 'risky' and '1 other coin this week link the same X post' in newer['reasons'][0]['text']
    (row,) = s['x_tracker']
    assert row['x']['url'] == 'https://x.com/news/status/123' and [c['mint'] for c in row['coins']] == [OTHER, MINT]
    assert newer['x_shared'] == older['x_shared'] == 1


def test_coins_that_pass_are_posted_to_discord_once(monkeypatch):
    posts = []

    class Ok:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(mc.requests, 'post', lambda url, json, timeout: posts.append((url, json)) or Ok())
    stub_sources(monkeypatch, {})
    monkeypatch.setattr(mc, 'pairs', lambda mints: {m: pool(liquidity=80_000 if m == MINT else 3_000, mint=m) for m in mints})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.on_message({'txType': 'migrate', 'mint': OTHER}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=4))
    assert posts == []                                                           # no webhook set: nothing sent
    for c in mc._state['coins'].values():
        c['checked'] = None
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://discord.example/hook')
    mc.scan_pass(NOW + timedelta(minutes=5))
    mc.scan_pass(NOW + timedelta(minutes=6))                                     # already checked: not posted again
    (url, body), = posts                                                         # the passing coin only
    embed = body['embeds'][0]
    assert url == 'https://discord.example/hook' and embed['title'].endswith('FLOKI')
    assert f'https://axiom.trade/token/{MINT}?chain=sol' in embed['fields'][-1]['value']


def test_the_scan_state_survives_a_restart(monkeypatch):
    stub_sources(monkeypatch, {MINT: 0.002})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=4))
    mc._state['coins'].clear()
    mc.load()
    assert mc.snapshot()['coins'][0]['verdict'] == 'pass'


# --- The page -----------------------------------------------------------------------------

@pytest.fixture
def api():
    dashboard._cache.clear()
    return dashboard.app.test_client()


def test_the_page_and_scanner_api_load(api):
    mc.on_message({'txType': 'create', 'mint': MINT, 'name': 'Floki', 'symbol': 'FLOKI'}, NOW)
    assert api.get('/memecoins').status_code == 200
    s = api.get('/api/memecoins/scanner').get_json()
    assert s['launches'][0]['mint'] == MINT and s['rules']['check_delay_min'] == 3


def test_alpaca_memecoins_list_prices_and_says_when_one_has_none(api, monkeypatch):
    hours = pd.date_range(end=NOW.replace(minute=0), periods=169, freq='h')
    monkeypatch.setitem(cb.CFG, 'watch_only', ['PEPE/USD', 'GONE/USD'])
    monkeypatch.setattr(cb, 'get_data_client', lambda *a: None)
    monkeypatch.setattr(cb, 'load_bars', lambda client, symbols, start, end=None: {   # PEPE doubles over the week
        'PEPE/USD': pd.DataFrame({'Close': np.linspace(0.000005, 0.00001, 169)}, index=hours)})
    pepe, gone = api.get('/api/memecoins/alpaca').get_json()['rows']
    assert pepe['change_7d'] == pytest.approx(100, abs=0.5) and 'error' in gone
