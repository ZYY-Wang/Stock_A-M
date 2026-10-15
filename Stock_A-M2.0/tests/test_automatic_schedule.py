from datetime import datetime, timedelta, timezone

from stock_monitor.web import automatic_refresh_allowed, fresh_refresh_status


def moment(weekday_date, hour, minute):
    return datetime.fromisoformat(f'{weekday_date}T{hour:02d}:{minute:02d}:00+08:00')


def test_automatic_market_requests_only_run_during_weekday_market_window():
    monday = '2026-09-28'
    saturday = '2026-09-26'
    assert not automatic_refresh_allowed(moment(saturday, 10, 30))
    assert not automatic_refresh_allowed(moment(monday, 9, 19))
    assert automatic_refresh_allowed(moment(monday, 9, 20))
    assert automatic_refresh_allowed(moment(monday, 15, 45))
    assert not automatic_refresh_allowed(moment(monday, 15, 46))
    calendar = type('Calendar', (), {'is_trading_day': lambda self, value: False})()
    assert not automatic_refresh_allowed(moment(monday, 10, 30), calendar)


def test_machine_selection_can_reuse_only_a_recent_successful_base_refresh():
    now = moment('2026-09-28', 14, 0)
    status = {'running': False, 'last_ok': True,
              'last_finished_at': (now - timedelta(minutes=9)).isoformat()}
    assert fresh_refresh_status(status, now)
    status['last_finished_at'] = (now - timedelta(minutes=13)).isoformat()
    assert not fresh_refresh_status(status, now)
    status['last_finished_at'] = now.astimezone(timezone.utc).isoformat()
    assert fresh_refresh_status(status, now)
    status['last_ok'] = False
    assert not fresh_refresh_status(status, now)
    status.update(last_ok=True, running=True)
    assert not fresh_refresh_status(status, now)
