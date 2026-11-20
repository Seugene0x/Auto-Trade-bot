"""Safety helpers in isolation."""
from datetime import date, datetime
from types import SimpleNamespace as NS

import pytest

import safety
from conftest import FakeClient
from strategy import MARKET_TZ


@pytest.fixture(autouse=True)
def limits(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, 'SAFETY', {'max_daily_loss_pct': 3, 'max_drawdown_pct': 15})
    monkeypatch.setattr(safety, 'HALT_FILE', str(tmp_path / 'HALT'))
    monkeypatch.setattr(safety, 'LOCK_FILE', str(tmp_path / 'lock'))


def test_daily_loss_limit():
    history = [('2026-01-05', 100.0)]
    assert safety.loss_limit_breach(96.0, history) is not None
    assert safety.loss_limit_breach(98.0, history) is None


def test_drawdown_limit_and_peak_reset():
    history = [('2026-01-02', 120.0), ('2026-01-05', 103.0)]
    assert 'below its peak' in safety.loss_limit_breach(101.0, history)
    assert safety.loss_limit_breach(101.0, history, peak_since='2026-01-05') is None


def test_no_history_means_no_breach():
    assert safety.loss_limit_breach(50.0, []) is None


def test_missed_trading_days():
    history = [('2026-11-13', 100.0)]                                   # a Friday
    missed = safety.missed_trading_days(FakeClient(), history, date(2026, 11, 20))
    assert missed == [date(2026, 11, d) for d in (16, 17, 18, 19)]
    assert safety.missed_trading_days(FakeClient(), [], date(2026, 11, 20)) == []


@pytest.mark.parametrize('now, expected', [
    (datetime(2026, 11, 20, 10, 0), date(2026, 11, 19)),   # Friday morning -> Thursday
    (datetime(2026, 11, 20, 16, 30), date(2026, 11, 20)),  # Friday after the close
    (datetime(2026, 11, 21, 12, 0), date(2026, 11, 20)),   # Saturday
    (datetime(2026, 11, 23, 9, 35), date(2026, 11, 20)),   # Monday at the bot's run time
])
def test_last_completed_session(now, expected):
    assert safety.last_completed_session(FakeClient(), now.replace(tzinfo=MARKET_TZ)) == expected


def account(number='PA123', blocked=False):
    return NS(account_number=number, trading_blocked=blocked, account_blocked=False)


def test_account_lock():
    safety.check_account(account(), 'paper')
    safety.check_account(account('987LIVE'), 'live')
    with pytest.raises(safety.SafetyError):
        safety.check_account(account('987LIVE'), 'paper')
    with pytest.raises(safety.SafetyError):
        safety.check_account(account(), 'live')
    with pytest.raises(safety.SafetyError):
        safety.check_account(account(blocked=True), 'paper')


def test_halt_and_resume():
    assert safety.halt_reason() is None
    safety.halt('vacation')
    assert 'vacation' in safety.halt_reason()
    assert safety.resume() is True
    assert safety.halt_reason() is None and safety.resume() is False


def test_run_lock_blocks_a_second_run():
    with safety.run_lock():
        with pytest.raises(safety.RunInProgress):
            with safety.run_lock():
                pass
    with safety.run_lock():                                              # released afterwards
        pass


def test_price_deviation():
    assert safety.price_deviation_pct(105, 100) == pytest.approx(5)
