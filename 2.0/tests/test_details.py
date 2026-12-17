import json
import sqlite3
from fastapi.testclient import TestClient
from stock_monitor.web import create_app
from datetime import date
from stock_monitor import details
from stock_monitor.core import Store


def test_detail_cache_offline_and_validation(tmp_path, monkeypatch):
    client=TestClient(create_app(tmp_path))
    assert client.get('/api/stocks/invalid/detail').status_code==422
    assert client.get('/api/stocks/000988/detail').json()['cached'] is False
    calls=[]
    def fetch(ticker):
        calls.append(ticker)
        return [dict(date=date.today().isoformat(),open=10,close=11,high=12,low=9,volume=100)]
    monkeypatch.setattr('stock_monitor.details.fetch_daily',fetch)
    data=client.post('/api/stocks/000988/detail/refresh').json()
    assert data['rows'][0]['close']==11
    assert len(calls)==2
    assert client.get('/api/stocks/000988/detail').json()['cached']
    assert len(calls)==2
    def fail(ticker):
        raise ValueError('offline')
    monkeypatch.setattr('stock_monitor.details.fetch_daily',fail)
    data=client.post('/api/stocks/000988/detail/refresh').json()
    assert len(data['warnings'])==2
    assert data['rows'][0]['close']==11


def test_eastmoney_daily_history_parser(monkeypatch):
    seen = {}
    def history(secid, start, end, adjust):
        seen.update(secid=secid, start=start, end=end, adjust=adjust)
        return {'raw': {'data': {'klines': [
            '2026-09-11,10.00,10.50,10.80,9.90,12345,99887766,8.20,5.00,0.50,3.21'
        ]}}}
    monkeypatch.setattr(details.DFCF, 'history', history)
    rows = details.fetch_daily('sz000988')
    assert seen['secid'] == '0.000988'
    assert seen['adjust'] == 1
    assert rows == [{'date': '2026-09-11', 'open': 10.0, 'close': 10.5, 'high': 10.8,
                     'low': 9.9, 'volume': 12345.0, 'amount': 99887766.0,
                     'amplitude': 8.2, 'pct_change': 5.0, 'change': 0.5,
                     'turnover': 3.21}]


def test_manual_eastmoney_quote_refresh_is_independent(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path))
    quote = {'close': 30.86, 'pct_change': 10.02, 'amount': 1.04e9, 'turnover': 8.8,
             'market_cap': 12e9, 'float_market_cap': 9e9, 'pe': 24.5, 'pb': 3.2,
             'quote_time': '2026-09-11T15:00:00+08:00'}
    calls = []
    monkeypatch.setattr(details, 'fetch_quote', lambda code: calls.append(code) or quote)
    data = client.post('/api/stocks/002902/detail/quote/refresh').json()
    assert calls == ['002902']
    assert data['snapshot']['turnover'] == 8.8
    assert data['snapshot']['market_cap'] == 12e9
    assert data['quote_fetched_at']
    assert client.get('/api/stocks/002902/detail').json()['snapshot']['pe'] == 24.5
    monkeypatch.setattr(details, 'fetch_quote', lambda code: (_ for _ in ()).throw(ValueError('offline')))
    data = client.post('/api/stocks/002902/detail/quote/refresh').json()
    assert data['warnings'] == ['东方财富当前行情更新失败，若有缓存则继续显示缓存']
    assert data['snapshot']['close'] == 30.86


def test_machine_board_streak_is_unknown_until_history_is_cached(tmp_path):
    db = tmp_path / 'data' / 'market.db'
    store = Store(db)
    store.initialize()
    store.conn.execute(
        'INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
        ('industry', 'BK1032', '风电设备', '2026-09-30', 'rule', 1, '{}', 0),
    )
    store.conn.execute(
        'INSERT INTO sector_snapshot VALUES (?,?,?,?,?,?,?,?,?,?)',
        ('2026-09-30T15:00:00+08:00', 'industry', 'BK1032', '风电设备',
         0.58, 100, None, None, None, None),
    )
    store.conn.commit()
    store.close()
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    item = client.get('/api/machine-watchlist').json()['items'][0]
    assert item['streak'] is None

    rows = [
        {'date': f'2026-09-{day:02d}', 'close': close}
        for day, close in enumerate([100, 99, 101, 102, 103, 104], 25)
    ]
    with sqlite3.connect(db) as conn:
        details.initialize_detail_cache(conn)
        conn.execute(
            'INSERT INTO detail_cache VALUES (?,?,?,?,?)',
            ('90.BK1032', json.dumps(rows), '2026-09-30', '2026-09-30', '东方财富'),
        )
    item = client.get('/api/machine-watchlist').json()['items'][0]
    assert item['streak'] == 4


def test_machine_board_explicit_unknown_streak_does_not_use_stale_cache(tmp_path):
    db = tmp_path / 'data' / 'market.db'
    store = Store(db)
    store.initialize()
    store.conn.execute(
        'INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
        ('industry', 'BK1032', '风电设备', '2026-09-30', 'rule', 1,
         json.dumps({
             'signals': ['rule'], 'streak': None,
             'history_date': None, 'history_source': None,
         }), 0),
    )
    store.conn.commit()
    store.close()
    rows = [
        {'date': f'2026-09-{day:02d}', 'close': close}
        for day, close in enumerate([100, 99, 101, 102, 103, 104], 25)
    ]
    with sqlite3.connect(db) as conn:
        details.initialize_detail_cache(conn)
        conn.execute(
            'INSERT INTO detail_cache VALUES (?,?,?,?,?)',
            ('90.BK1032', json.dumps(rows), 'old', 'old', '东方财富'),
        )

    item = TestClient(create_app(tmp_path, auto_refresh_seconds=0)).get(
        '/api/machine-watchlist'
    ).json()['items'][0]

    assert item['streak'] is None
    assert item['streak_date'] is None
    assert item['streak_source'] is None


def test_sector_detail_keeps_streak_unknown_when_eastmoney_is_unavailable(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        'stock_monitor.web.TradingCalendar.is_trading_day', lambda self, value: True
    )
    store = Store(tmp_path / 'data' / 'market.db')
    store.initialize()
    store.conn.execute(
        'INSERT INTO sector_snapshot VALUES (?,?,?,?,?,?,?,?,?,?)',
        ('2026-09-30T15:00:00+08:00', 'industry', 'BK1279', '非白酒',
         1.19, 100, None, None, None, None),
    )
    store.conn.commit()
    store.close()
    monkeypatch.setattr(
        details, 'fetch_sector_daily',
        lambda code: (_ for _ in ()).throw(details.requests.ConnectionError('offline')),
    )
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))
    data = client.post('/api/sectors/BK1279/detail/refresh').json()
    assert data['cached'] is False
    assert data['rows'] == []
    assert data['snapshot']['streak'] is None
    assert data['warnings'] == [
        '东方财富板块日线更新失败，若有缓存则继续显示缓存'
    ]


def test_sector_detail_allows_explicit_refresh_on_non_trading_day(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        'stock_monitor.web.TradingCalendar.is_trading_day', lambda self, value: False
    )
    rows = [
        {'date': '2026-09-30', 'open': 10, 'close': 11, 'high': 12, 'low': 9,
         'volume': 100, 'pct_change': 3.02}
    ]
    monkeypatch.setattr(
        details, 'fetch_sector_daily', lambda code: calls.append(code) or rows
    )
    store = Store(tmp_path / 'data' / 'market.db')
    store.initialize()
    store.conn.execute(
        'INSERT INTO sector_snapshot VALUES (?,?,?,?,?,?,?,?,?,?)',
        ('2026-09-28T15:00:00+08:00', 'concept', 'BK0870', '单抗概念',
         0.12, 100, None, None, None, None),
    )
    store.set_metadata('machine_board_quotes', json.dumps({
        'fetched_at': '2026-09-30T15:40:00+08:00',
        'items': [{
            'code': 'BK0870', 'close': 1687.73, 'pct_change': 3.02,
            'quote_time': '2026-09-30T15:39:30+08:00',
        }],
    }))
    store.conn.commit()
    store.close()
    client = TestClient(create_app(tmp_path, auto_refresh_seconds=0))

    initial = client.get('/api/sectors/BK0870/detail').json()
    assert initial['refresh_allowed'] is True
    assert initial['cached'] is False
    assert calls == []

    refreshed = client.post('/api/sectors/BK0870/detail/refresh').json()

    assert refreshed['cached'] is True
    assert refreshed['rows'] == rows
    assert refreshed['warnings'] == []
    assert refreshed['snapshot']['trade_date'] == '2026-09-30'
    assert refreshed['snapshot']['pct_change'] == 3.02
    assert refreshed['snapshot']['close'] == 1687.73
    assert calls == ['BK0870']
    assert client.get('/api/refresh-notices').json()['items'] == []
