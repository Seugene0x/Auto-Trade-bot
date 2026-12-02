"""The memecoin scanner and its page: every verdict rule, the feed, check timing, the 1- and
24-hour prices and the scorecard. No network: every data source is stubbed."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import crypto_bot as cb
import dashboard
import memecoins as mc

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
MINT, OTHER = 'Bi7jvVurRrnQ5Ca9pgPUQzELcpS4mkM4skLcwie9pump', '22kTZpQYMe4NcdsTwE3JJoqGXdWRGiRRVidfiDFopump'
CLEAN = {'mint_authority': None, 'freeze_authority': None, 'extensions': ['metadataPointer'], 'program': 'Token-2022'}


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
    monkeypatch.setattr(mc, 'rugcheck', lambda mint: {'risks': [], 'score_normalised': 1, 'lpLockedPct': 100} if rug is None else rug)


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


def test_no_pool_yet_is_retried_and_after_30_minutes_fails(monkeypatch):
    stub_sources(monkeypatch, {})
    mc.on_message({'txType': 'migrate', 'mint': MINT}, NOW)
    mc.scan_pass(NOW + timedelta(minutes=10))
    assert not mc.snapshot()['coins'][0]['checked']
    mc.scan_pass(NOW + timedelta(minutes=31))
    c = mc.snapshot()['coins'][0]
    assert c['verdict'] == 'fail' and 'liquidity' in c['reasons'][0]['text'] and c['price_checked'] is None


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
