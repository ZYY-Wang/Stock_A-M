from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from stock_monitor.refresh_notices import RefreshNotices
from stock_monitor.refresh_state import RefreshState
from stock_monitor.web import create_app


def client(root):
    return TestClient(create_app(root, auto_refresh_seconds=0))


def test_failures_persist_across_services_restarts_and_later_success(tmp_path, monkeypatch):
    result = {'ok': False, 'warnings': ['个股断连\n保留旧缓存'],
              'results': [{'module': 'stocks', 'ok': False, 'error': 'RemoteDisconnected'}]}
    monkeypatch.setattr('stock_monitor.web.TradingCalendar.is_trading_day',
                        lambda self, value: True)
    monkeypatch.setattr('stock_monitor.refresh.refresh_spot', lambda root: dict(result))
    monkeypatch.setattr('stock_monitor.web.refresh_watchlist_histories', lambda path: [])
    monkeypatch.setattr('stock_monitor.web.refresh_watchlist_sector_histories', lambda path: [])
    monkeypatch.setattr('stock_monitor.web.refresh_machine_board_quotes', lambda path: {'warnings': []})
    internal, public = client(tmp_path), client(tmp_path)
    assert internal.post('/api/refresh').json()['ok'] is False
    notices = public.get('/api/refresh-notices').json()['items']
    assert len(notices) == 1
    assert notices[0]['message'] == '个股断连\n保留旧缓存'
    assert notices[0]['details']['results'][0]['error'] == 'RemoteDisconnected'
    assert client(tmp_path).get('/api/refresh-notices').json()['items'] == notices
    result.update(ok=True, warnings=[], results=[])
    assert internal.post('/api/refresh').json()['ok']
    assert public.get('/api/refresh-notices').json()['items'] == notices
    assert public.get('/api/refresh-status').json()['notice_count'] == 1


def test_bootstrap_imports_last_failure_once_and_frontend_delivery_is_idempotent(tmp_path):
    state = RefreshState(tmp_path / 'data')
    state.write({'running': False, 'last_ok': False, 'last_started_at': '2026-09-23T14:00:00+08:00',
                 'last_finished_at': '2026-09-23T14:00:05+08:00', 'last_warnings': ['旧失败记录']})
    first, second = client(tmp_path), client(tmp_path)
    assert len(first.get('/api/refresh-notices').json()['items']) == 1
    notice = {'source': '行情刷新', 'message': '浏览器断网', 'event_key': 'unique-retry',
              'created_at': '2026-09-23T07:00:00Z'}
    for instance in (first, second):
        assert instance.post('/api/refresh-notices', json=notice).status_code == 200
    items = first.get('/api/refresh-notices').json()['items']
    assert len(items) == 2
    assert items[0]['message'] == '浏览器断网'
    assert datetime.fromisoformat(items[0]['created_at']) == datetime(2026, 9, 23, 7, tzinfo=timezone.utc)


def test_multiple_refresh_sources_are_recorded(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError('simulated connection failure')
    monkeypatch.setattr('stock_monitor.web.run_machine_selection', fail)
    monkeypatch.setattr('stock_monitor.details.fetch_quote', fail)
    monkeypatch.setattr('stock_monitor.details.fetch_daily', fail)
    monkeypatch.setattr('stock_monitor.activity.fetch_activity', fail)
    app = client(tmp_path)
    assert app.post('/api/machine-watchlist/refresh').status_code == 422
    assert app.post('/api/stocks/000001/detail/quote/refresh').status_code == 200
    assert app.post('/api/stocks/000001/detail/refresh').status_code == 200
    assert app.post('/api/board-activity/refresh').status_code == 502
    items = app.get('/api/refresh-notices').json()['items']
    assert len(items) == 4
    assert {x['source'] for x in items} == {'手动机选', '个股行情 · 000001', '个股日线 · 000001', '大盘异动'}
    assert all(x['message'] and x['created_at'] for x in items)


def test_retention_and_concurrent_deduplication(tmp_path):
    store = RefreshNotices(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: RefreshNotices(tmp_path).add('source', 'one event', event_key='same'), range(12)))
    assert len(store.list()) == 1
    for i in range(505):
        store.add('source', str(i))
    items = store.list()
    assert len(items) == 500
    assert items[0]['message'] == '504'
    assert items[-1]['message'] == '5'


def test_notice_page_static_resources_and_public_auth(tmp_path, monkeypatch):
    app = client(tmp_path)
    html = app.get('/').text
    assert html.index('data-page="machine"') < html.index(
        'id="refresh-notices-link" data-page="notices"'
    ) < html.index('href="/dfcf-test"')
    assert 'id="notices-page"' in html
    assert 'src="/refresh-notices.js' in html
    assert 'href="/refresh-notices"' not in html
    for path in ('/refresh-notices', '/refresh-notices.js', '/notice-client.js'):
        response = app.get(path)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
    monkeypatch.setenv('STOCK_MONITOR_ACCESS_PASSWORD', 'test-password')
    protected = client(tmp_path)
    assert protected.get('/api/refresh-notices').status_code == 401
    assert protected.post('/api/refresh-notices', json={}).status_code == 401
    assert protected.get('/api/refresh-notices', auth=('stock', 'test-password')).status_code == 200
