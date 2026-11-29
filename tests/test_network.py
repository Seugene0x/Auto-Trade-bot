"""network.py and its use in both bots: which errors are worth retrying, retries that stop
in time, orders that are never resent, requests that can't hang, and logs that never
contain a webhook URL."""
import importlib
import json
import logging
import socket
import time
from types import SimpleNamespace as NS

import pytest
import requests
from alpaca.common.exceptions import APIError

import network
import trader
from conftest import FakeClient

WEBHOOK = 'https://discord.com/api/webhooks/123456789/SECRET-TOKEN-abc'
DNS_DOWN = (f"HTTPSConnectionPool(host='discord.com', port=443): Max retries exceeded with url: {WEBHOOK} "
            f"(Caused by NameResolutionError(\"Failed to resolve 'discord.com' ([Errno 8] nodename nor "
            f"servname provided, or not known)\"))")
log = logging.getLogger('test-network')


def http_error(code):
    return requests.HTTPError(f'{code} Error for url: {WEBHOOK}', response=NS(status_code=code))


@pytest.mark.parametrize('exc, transient', [
    (requests.ConnectionError(DNS_DOWN), True),
    (requests.ReadTimeout(f'read timed out: {WEBHOOK}'), True),
    (http_error(503), True),
    (http_error(429), True),
    (APIError('{"code": 1, "message": "busy"}', requests.HTTPError(response=NS(status_code=504))), True),
    (http_error(401), False),                    # bad keys: retrying won't fix them
    (http_error(422), False),                    # a rejected order
    (ValueError('bad data'), False),             # our own bug
])
def test_only_network_blips_count_as_transient(exc, transient):
    assert network.is_transient(exc) is transient


@pytest.mark.parametrize('exc', [requests.ConnectionError(DNS_DOWN), requests.ReadTimeout(WEBHOOK),
                                 http_error(404), http_error(503)])
def test_error_descriptions_never_contain_the_url(exc):
    text = network.describe(exc)
    assert 'SECRET-TOKEN' not in text and '123456789' not in text and 'discord.com' not in text
    assert text.startswith(type(exc).__name__)


def test_a_dns_failure_says_so():
    assert 'DNS lookup failed' in network.describe(requests.ConnectionError(DNS_DOWN))


def test_reads_ride_out_a_blip(monkeypatch):
    sleeps, calls = [], []
    monkeypatch.setattr(network.time, 'sleep', sleeps.append)

    class Client:
        def get_account(self):
            calls.append(1)
            if len(calls) < 3:
                raise requests.ConnectionError(DNS_DOWN)
            return 'account'

    assert network.Retrying(Client(), log).get_account() == 'account'
    assert sleeps == [5, 15]


def test_retries_stop_after_the_last_delay(monkeypatch):
    monkeypatch.setattr(network.time, 'sleep', lambda s: None)

    class Client:
        def get_clock(self):
            raise requests.ConnectionError(DNS_DOWN)

    with pytest.raises(requests.ConnectionError):
        network.Retrying(Client(), log, delays=(1, 2)).get_clock()


def test_orders_and_real_errors_are_never_retried(monkeypatch):
    monkeypatch.setattr(network.time, 'sleep', lambda s: pytest.fail('should not have waited'))
    calls = []

    class Client:
        def submit_order(self, req):                 # the reply was lost, not necessarily the order
            calls.append(req)
            raise requests.ConnectionError(DNS_DOWN)

        def get_account(self):
            calls.append('account')
            raise http_error(401)

    client = network.Retrying(Client(), log)
    with pytest.raises(requests.ConnectionError):
        client.submit_order('buy')
    with pytest.raises(requests.HTTPError):
        client.get_account()
    assert calls == ['buy', 'account']


def test_a_stalled_connection_times_out_instead_of_hanging():
    from alpaca.trading.client import TradingClient
    # The OS accepts the connection but nothing ever answers: a stalled request.
    server = socket.create_server(('127.0.0.1', 0))
    url = f'http://127.0.0.1:{server.getsockname()[1]}'
    client = network.safe_client(TradingClient('key', 'secret', url_override=url), timeout=(1, 0.5))
    try:
        with pytest.raises(requests.Timeout) as err:
            client.get_clock()
    finally:
        server.close()
    assert network.is_transient(err.value)       # so Retrying tries the read again


@pytest.mark.parametrize('make_client', [
    lambda: importlib.import_module('common').get_client(),
    lambda: importlib.import_module('common').get_data_client(),
    lambda: importlib.import_module('crypto_bot').get_trading_client('key', 'secret'),
    lambda: importlib.import_module('crypto_bot').get_data_client('key', 'secret'),
])
def test_every_alpaca_client_times_out_and_never_resends(make_client, monkeypatch):
    monkeypatch.setenv('ALPACA_API_KEY', 'key')
    monkeypatch.setenv('ALPACA_SECRET_KEY', 'secret')
    sent = []
    monkeypatch.setattr(requests.Session, 'request', lambda self, method, url, **kw: sent.append(kw))
    client = make_client()
    client._session.request('GET', 'http://example.invalid')
    client._session.request('GET', 'http://example.invalid', timeout=99)
    assert [kw['timeout'] for kw in sent] == [network.TIMEOUT, 99]    # an explicit timeout still wins
    assert client._retry == 0


def test_an_order_answered_504_is_sent_once(monkeypatch):
    """A 504 can arrive after Alpaca accepted the order: resending it would buy twice."""
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import MarketOrderRequest
    calls = []

    def gateway_timeout(self, method, url, **kw):
        calls.append(method)
        r = requests.Response()
        r.status_code, r._content = 504, b'{"code": 1, "message": "gateway timeout"}'
        return r

    monkeypatch.setattr(requests.Session, 'request', gateway_timeout)
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    client = network.safe_client(TradingClient('key', 'secret'))
    with pytest.raises(APIError):
        client.submit_order(MarketOrderRequest(symbol='NVDA', qty=1, side=OrderSide.BUY, time_in_force=TimeInForce.DAY))
    assert calls == ['POST']


@pytest.mark.parametrize('module, func, var', [
    ('trader', 'notify', 'DISCORD_WEBHOOK_URL'),
    ('trader', 'heartbeat', 'HEALTHCHECK_URL'),
    ('crypto_bot', 'notify', 'CRYPTO_DISCORD_WEBHOOK_URL'),
    ('crypto_bot', 'heartbeat', 'CRYPTO_HEALTHCHECK_URL'),
])
def test_a_failed_alert_never_logs_its_url(module, func, var, monkeypatch):
    mod = importlib.import_module(module)
    monkeypatch.setenv(var, WEBHOOK)
    monkeypatch.setattr(mod, 'DRY_RUN', False)

    def offline(url, **kwargs):
        raise requests.ConnectionError(DNS_DOWN.replace(WEBHOOK, url))

    monkeypatch.setattr(mod.requests, 'post', offline)
    logged = []
    monkeypatch.setattr(mod.log, 'warning', lambda msg, *a, **k: logged.append(msg))
    getattr(mod, func)(*(('title', {'a': 1}) if func == 'notify' else ()))
    assert len(logged) == 1
    assert 'SECRET-TOKEN' not in logged[0] and '123456789' not in logged[0]
    assert 'ConnectionError (DNS lookup failed' in logged[0]


def test_stock_bot_counts_runs_lost_to_the_network_and_reports_when_back(env):
    trader.record_offline()
    trader.record_offline()
    assert json.load(open(trader.STATE_FILE))['offline']['skipped'] == 2
    env.history([(str(env.last_session()), 9_100)])
    env.run(FakeClient({'NVDA': 70}, cash=0))
    assert 'Bot back online' in env.alerts
    assert 'offline' not in json.load(open(trader.STATE_FILE))


def test_missing_keys_name_the_setting(monkeypatch):
    import common
    monkeypatch.delenv('ALPACA_SECRET_KEY', raising=False)
    monkeypatch.setenv('ALPACA_API_KEY', 'set')
    with pytest.raises(RuntimeError, match=r'^ALPACA_SECRET_KEY is not set\. Copy \.env\.example'):
        common.require_env('ALPACA_API_KEY', 'ALPACA_SECRET_KEY')
