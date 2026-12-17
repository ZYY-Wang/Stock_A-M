from datetime import datetime, timedelta, timezone
import sqlite3

from fastapi.testclient import TestClient

from stock_monitor import DFCF
from stock_monitor.machine_selection import claim_machine_selection_attempt
from stock_monitor.web import create_app


def test_failed_machine_attempt_waits_across_connections(tmp_path):
    db = tmp_path / 'attempts.db'
    now = datetime(2026, 9, 23, 14, tzinfo=timezone.utc)
    slot = '2026-09-23T14:00'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT)')
        assert claim_machine_selection_attempt(conn, slot, now)
    with sqlite3.connect(db) as conn:
        assert not claim_machine_selection_attempt(conn, slot, now + timedelta(seconds=30))
        assert not claim_machine_selection_attempt(conn, slot, now + timedelta(seconds=599))
        assert claim_machine_selection_attempt(conn, slot, now + timedelta(seconds=600))
        conn.execute('INSERT OR REPLACE INTO app_metadata VALUES (?,?)',
                     ('machine_selection_run_slot', slot))
        conn.commit()
        assert not claim_machine_selection_attempt(conn, slot, now + timedelta(minutes=10))
        assert claim_machine_selection_attempt(conn, '2026-09-23T15:30', now + timedelta(minutes=90))


def test_watch_polls_reuse_quotes_and_back_off_on_failure(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    client.post('/api/watchlist', json={
        'item_type': 'industry', 'item_code': 'BK0001', 'item_name': '测试板块',
    })
    calls = []
    clock = [100.0]
    monkeypatch.setattr('stock_monitor.web.time.monotonic', lambda: clock[0])
    monkeypatch.setattr('stock_monitor.web.automatic_refresh_allowed', lambda *args: True)

    def quote(codes):
        calls.append(tuple(codes))
        if len(calls) == 2:
            raise DFCF.requests.ConnectionError('offline')
        return {'raw': {'data': {'diff': [
            {'f12': 'BK0001', 'f2': 100, 'f3': 1, 'f124': 1790140000}
        ]}}}

    monkeypatch.setattr(DFCF, 'quotes', quote)
    def read():
        return client.get('/api/watchlist?quotes=true').json()['items'][0]
    assert read()['current_price'] == 100
    for _ in range(12):
        assert read()['current_price'] == 100
    assert len(calls) == 1
    clock[0] += 60
    assert read()['quote_live'] is False
    for _ in range(12):
        assert read()['quote_live'] is False
    assert len(calls) == 2
    clock[0] += 60
    assert read()['current_price'] == 100
    assert len(calls) == 3
