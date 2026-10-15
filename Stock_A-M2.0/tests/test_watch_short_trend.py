import json
import sqlite3

from fastapi.testclient import TestClient

from stock_monitor.details import initialize_detail_cache
from stock_monitor.web import create_app


def test_watch_trend_uses_same_history_as_detail_without_snapshot_mixing(tmp_path):
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    for kind, code in [('stock', '000001'), ('stock', '000002'), ('industry', 'BK0001')]:
        client.post('/api/watchlist', json={
            'item_type': kind, 'item_code': code, 'item_name': code,
        })
    history = [
        {'date': f'2026-09-{i:02d}', 'close': close, 'volume': 100}
        for i, close in enumerate([90, 100, 105, 103, 109, 108, 112], 1)
    ]
    with sqlite3.connect(tmp_path / 'data' / 'market.db') as conn:
        initialize_detail_cache(conn)
        conn.execute(
            'INSERT INTO detail_cache VALUES (?,?,?,?,?)',
            ('sz000001', json.dumps(history), '2099-01-01', '2099-01-01', '东方财富'),
        )
    items = {x['item_code']: x for x in client.get('/api/watchlist').json()['items']}
    detail = client.get('/api/stocks/000001/detail').json()
    expected = [{key: row[key] for key in ('date', 'close')} for row in detail['rows'][-6:]]
    assert items['000001']['short_trend_rows'] == expected
    assert len(expected) == 6
    assert items['000002']['short_trend_rows'] == []
    assert 'short_trend_rows' not in items['BK0001']

    # The next list load must reflect newly refreshed history.
    history[-1]['close'] = 107
    with sqlite3.connect(tmp_path / 'data' / 'market.db') as conn:
        conn.execute('UPDATE detail_cache SET payload=? WHERE ticker=?',
                     (json.dumps(history), 'sz000001'))
    updated = {x['item_code']: x for x in client.get('/api/watchlist').json()['items']}
    assert updated['000001']['short_trend_rows'][-1]['close'] == 107

    with sqlite3.connect(tmp_path / 'data' / 'market.db') as conn:
        conn.execute("UPDATE detail_cache SET payload='broken json' WHERE ticker='sz000001'")
    broken = {x['item_code']: x for x in client.get('/api/watchlist').json()['items']}
    assert broken['000001']['short_trend_rows'] == []
