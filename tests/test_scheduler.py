"""The Docker scheduler: when it runs, in New York time, whatever the server's clock."""
from datetime import datetime, timedelta, timezone

import pytest

import scheduler
from strategy import MARKET_TZ


def ny(*args):
    return datetime(*args, tzinfo=MARKET_TZ)


@pytest.mark.parametrize('now, expected', [
    (ny(2026, 11, 23, 9, 0),  ny(2026, 11, 23, 10, 0)),    # Monday morning: today
    (ny(2026, 11, 23, 10, 0), ny(2026, 11, 24, 10, 0)),    # exactly at run time: the next one
    (ny(2026, 11, 20, 11, 0), ny(2026, 11, 23, 10, 0)),    # Friday after the run: Monday
    (ny(2026, 11, 22, 12, 0), ny(2026, 11, 23, 10, 0)),    # Sunday: Monday
])
def test_next_run_is_the_next_weekday_at_ten(now, expected):
    assert scheduler.next_run(now) == expected


def test_next_run_uses_new_york_time_on_a_utc_server():
    utc_now = datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc)      # 9:00 in New York
    assert scheduler.next_run(utc_now) == ny(2026, 11, 23, 10, 0)


def test_next_run_follows_daylight_saving_time():
    run = scheduler.next_run(ny(2027, 3, 12, 11, 0))                   # clocks change Sunday Mar 14
    assert run == ny(2027, 3, 15, 10, 0)
    assert run.utcoffset() == timedelta(hours=-4)                      # 10:00 EDT, not EST


@pytest.mark.parametrize('now, last_run, missed', [
    (ny(2026, 11, 23, 11, 0), '2026-11-20', True),     # down at 10:00 Monday, back at 11:00
    (ny(2026, 11, 23, 11, 0), '2026-11-23', False),    # already ran today
    (ny(2026, 11, 23, 9, 59), '2026-11-20', False),    # not run time yet
    (ny(2026, 11, 23, 17, 0), '2026-11-20', False),    # market closed: wait for tomorrow
    (ny(2026, 11, 21, 11, 0), '2026-11-20', False),    # Saturday
    (ny(2026, 11, 23, 11, 0), None, True),             # brand-new install
])
def test_catch_up_only_for_a_missed_run_during_market_hours(now, last_run, missed):
    assert scheduler.missed_today(now, last_run) is missed


def test_status_file_tells_the_dashboard_the_next_run(tmp_path, monkeypatch):
    import dashboard
    monkeypatch.setattr(scheduler, 'STATUS_FILE', str(tmp_path / 'schedule.json'))
    scheduler.write_status(ny(2026, 11, 23, 10, 0))
    monkeypatch.setattr(dashboard, 'DATA_DIR', str(tmp_path))
    info = dashboard.schedule_info(datetime(2026, 11, 22, 12, 0))
    assert info == {'installed': True, 'source': 'docker', 'next_run': '2026-11-23T10:00:00-05:00'}
