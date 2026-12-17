import pytest
from stock_monitor import DFCF, xinlang, sina


def test_sina_entry_unchanged():
    assert xinlang.stocks is sina.stocks
    assert xinlang.market_summary is sina.market_summary


def test_dfcf_read_only_parameters(monkeypatch):
    seen=[]
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'rc':0,'data':{'total':2,'diff':[]}}
    def get(url,**kwargs):
        seen.append((url,kwargs))
        return Response()
    monkeypatch.setattr(DFCF.SESSION,'get',get)
    result=DFCF.boards('concept',size=5)
    assert result['raw']['data']['total']==2
    assert seen[0][1]['params']['fs']=='m:90 t:3'
    DFCF.stocks(size=5)
    assert seen[-1][1]['params']['fid']=='f12'
    DFCF.boards('industry',size=5,period=20)
    assert seen[-1][1]['params']['fid']=='f110'
    DFCF.fund_flow_boards('industry',period=5,descending=False,size=10)
    assert seen[-1][1]['params']['fs']=='m:90 s:4'
    assert seen[-1][1]['params']['fid']=='f164'
    assert seen[-1][1]['params']['po']==0
    DFCF.fund_flow_boards('concept',period=10,size=10)
    assert seen[-1][1]['params']['fs']=='m:90 t:3'
    assert seen[-1][1]['params']['fid']=='f174'
    assert seen[0][1]['timeout']==(5,15)
    DFCF.quotes(['1.000001','0.399001'])
    assert seen[-1][1]['params']['secids']=='1.000001,0.399001'
    DFCF.history('90.BK0420','20260601','20260911',0)
    assert seen[-1][1]['params']['fqt']==0
    DFCF.trends('1.000001',2)
    assert seen[-1][1]['params']['fields2']=='f51,f57'
    DFCF.activity(page=2,size=5)
    assert seen[-1][1]['params']['pageindex']==1


def test_invalid_arguments():
    with pytest.raises(ValueError): DFCF.boards('unknown')
    with pytest.raises(ValueError): DFCF.boards(period=10)
    with pytest.raises(ValueError): DFCF.fund_flow_boards(period=3)
    with pytest.raises(ValueError): DFCF.stocks(size=5000)
    with pytest.raises(ValueError): DFCF.quote('bad')
    with pytest.raises(ValueError): DFCF.quotes([])
    with pytest.raises(ValueError): DFCF.history('1.000001','20260912','20260101')


def test_empty_response_fails(monkeypatch):
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'rc':0,'data':None}
    monkeypatch.setattr(DFCF.SESSION,'get',lambda *a,**kw:Response())
    with pytest.raises(ValueError): DFCF.quote()


def test_primary_network_error_uses_backup(monkeypatch):
    seen=[]
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'rc':0,'data':{'f57':'000001'}}
    def get(url, **kwargs):
        seen.append(url)
        if url.startswith(DFCF.HOST):
            raise DFCF.requests.ConnectionError('primary closed')
        return Response()
    monkeypatch.setattr(DFCF.SESSION,'get',get)
    result=DFCF.quote()
    assert result['endpoint'].startswith(DFCF.FALLBACK_HOST)
    assert result['fallback_from']==DFCF.HOST
    assert len(seen)==2


@pytest.mark.parametrize('operation', [
    lambda: DFCF.quote(),
    lambda: DFCF.quotes(['1.000001', '0.399001']),
])
def test_realtime_quotes_use_reachable_official_last_resort(monkeypatch, operation):
    seen = []
    def fetch(host, path, params, session=DFCF.SESSION):
        seen.append(host)
        if host != DFCF.HISTORY_FALLBACK_HOST:
            raise DFCF.requests.ConnectionError('closed')
        return {'endpoint': host + path, 'raw': {'data': {'diff': []}}}
    monkeypatch.setattr(DFCF, '_request_once', fetch)

    result = operation()

    assert seen == [DFCF.HOST, DFCF.FALLBACK_HOST, DFCF.HISTORY_FALLBACK_HOST]
    assert result['endpoint'].startswith(DFCF.HISTORY_FALLBACK_HOST)
    assert result['fallback_from'] == DFCF.HOST


def test_constituents_use_reachable_official_clist_fallback(monkeypatch):
    seen = []
    def request(host, path, params, session=DFCF.SESSION):
        seen.append(host)
        if host != DFCF.HISTORY_FALLBACK_HOST:
            raise DFCF.requests.ConnectionError('closed')
        return {
            'endpoint': host + path,
            'raw': {'data': {'total': 1, 'diff': [{'f12': '000001'}]}},
        }
    monkeypatch.setattr(DFCF, '_request_once', request)

    result = DFCF.constituents('BK1015')

    assert seen == [DFCF.HOST, DFCF.FALLBACK_HOST, DFCF.HISTORY_FALLBACK_HOST]
    assert result['endpoint'].startswith(DFCF.HISTORY_FALLBACK_HOST)
    assert result['fallback_from'] == DFCF.HOST


def test_history_network_errors_use_eastmoney_history_fallback(monkeypatch):
    seen = []
    def request(host, path, params, session=DFCF.SESSION):
        seen.append((host, session))
        if host == DFCF.HISTORY_HOST:
            raise DFCF.requests.ConnectionError('closed')
        return {'endpoint': host + path}
    monkeypatch.setattr(DFCF, '_request_once', request)

    result = DFCF.history('90.BK0870', '20240801', '20500101', 0)

    assert seen == [
        (DFCF.HISTORY_HOST, DFCF.SESSION),
        (DFCF.HISTORY_HOST, DFCF.PROXY_SESSION),
        (DFCF.HISTORY_FALLBACK_HOST, DFCF.SESSION),
    ]
    assert result['endpoint'].startswith(DFCF.HISTORY_FALLBACK_HOST)
    assert result['fallback_from'] == DFCF.HISTORY_HOST


def test_constituent_pages_use_stable_stock_code_order(monkeypatch):
    requests = []

    def request(host, path, params):
        requests.append((path, params))
        return {'raw': {'data': {'total': 101, 'diff': []}}}

    monkeypatch.setattr(DFCF, '_request', request)
    DFCF.constituents('BK1015', page=1, size=100)
    DFCF.constituents('BK1015', page=2, size=100)

    assert [(p, q['fs'], q['pn'], q['pz'], q['fid']) for p, q in requests] == [
        ('/api/qt/clist/get', 'b:BK1015', 1, 100, 'f12'),
        ('/api/qt/clist/get', 'b:BK1015', 2, 100, 'f12'),
    ]
