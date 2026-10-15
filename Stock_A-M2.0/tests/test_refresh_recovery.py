import sqlite3
import pytest
from fastapi.testclient import TestClient
from stock_monitor import DFCF, machine_selection as machine
from stock_monitor.core import Store
from stock_monitor.web import create_app


def test_transient_disconnect_recovers_after_bounded_retry(monkeypatch):
    calls, pauses = [], []
    def request(host, path, params):
        calls.append(host)
        if len(calls) < 3:
            raise DFCF.requests.ConnectionError('closed')
        return {'endpoint': host + path}
    monkeypatch.setattr(DFCF, '_request_once', request)
    monkeypatch.setattr(DFCF.time, 'sleep', pauses.append)
    assert DFCF.quote()['endpoint'].startswith(DFCF.HISTORY_FALLBACK_HOST)
    assert calls == [DFCF.HOST, DFCF.FALLBACK_HOST, DFCF.HISTORY_FALLBACK_HOST]
    assert pauses == []


def test_permanent_failure_stops_and_business_errors_do_not_retry(monkeypatch):
    calls = []
    def fail(host, path, params):
        calls.append(host)
        raise DFCF.requests.ConnectionError('closed')
    monkeypatch.setattr(DFCF, '_request_once', fail)
    monkeypatch.setattr(DFCF.time, 'sleep', lambda delay: None)
    with pytest.raises(DFCF.requests.ConnectionError, match='有限重试后仍无响应'):
        DFCF.quote()
    assert calls == [
        DFCF.HOST, DFCF.FALLBACK_HOST, DFCF.HISTORY_FALLBACK_HOST,
    ] * 2
    calls.clear()
    def invalid(host, path, params):
        calls.append(host)
        raise ValueError('invalid response')
    monkeypatch.setattr(DFCF, '_request_once', invalid)
    with pytest.raises(ValueError):
        DFCF.quote()
    assert len(calls) == 1


@pytest.mark.parametrize('failed_pair', [None, *machine.FLOW_KEYS])
def test_machine_source_failure_preserves_pool_and_returns_useful_error(tmp_path, monkeypatch, failed_pair):
    db = tmp_path / 'data' / 'market.db'
    store = Store(db)
    store.initialize()
    old = ('stock', '000001', '原股票', 'old', 'old rule', 1, '{}', 1)
    store.conn.execute('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)', old)
    store.conn.commit()
    store.close()
    def fail(kind, period, *args):
        if failed_pair is None or (kind, period) == failed_pair:
            raise DFCF.requests.ConnectionError('closed')
        return {'raw': {'data': {'diff': [
            dict(f12='BK0001', f14='测试板块', f62=100, f164=100)
        ]}}}
    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', fail)
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    response = client.post('/api/machine-watchlist/refresh')
    assert response.status_code == 503
    assert '资金流读取失败' in response.json()['detail']
    assert '已保留上次机选结果' in response.json()['detail']
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT * FROM machine_watchlist').fetchall() == [old]


def test_no_matching_board_is_not_internal_server_error(tmp_path, monkeypatch):
    def no_boards(*args):
        raise ValueError('没有符合条件的板块')
    monkeypatch.setattr('stock_monitor.web.run_machine_selection', no_boards)
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    response = client.post('/api/machine-watchlist/refresh')
    assert response.status_code == 422
    assert '已保留上次机选结果' in response.json()['detail']


def test_manual_refresh_runs_on_non_trading_day(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        'stock_monitor.web.TradingCalendar.is_trading_day', lambda self, value: False
    )
    monkeypatch.setattr(
        'stock_monitor.refresh.refresh_spot',
        lambda root: calls.append(root) or {'ok': True, 'warnings': [], 'results': []},
    )
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    data = client.post('/api/refresh').json()
    assert data == {'ok': True, 'warnings': [], 'results': []}
    assert calls == [tmp_path]
    assert client.get('/api/refresh-status').json()['last_started_at'] is not None


def test_failed_base_refresh_skips_dependent_requests(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        'stock_monitor.web.TradingCalendar.is_trading_day', lambda self, value: True
    )
    monkeypatch.setattr(
        'stock_monitor.refresh.refresh_spot',
        lambda root: {'ok': False, 'warnings': ['source offline'], 'results': []},
    )
    monkeypatch.setattr(
        'stock_monitor.web.refresh_watchlist_histories',
        lambda db: calls.append('stocks') or [],
    )
    monkeypatch.setattr(
        'stock_monitor.web.refresh_watchlist_sector_histories',
        lambda db: calls.append('sectors') or [],
    )
    monkeypatch.setattr(
        'stock_monitor.web.refresh_machine_board_quotes',
        lambda db: calls.append('machine') or {'warnings': []},
    )
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    data = client.post('/api/refresh').json()
    assert data['ok'] is False
    assert data['dependent_refresh_skipped'] is True
    assert calls == []
