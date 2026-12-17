import json
import sqlite3

import pandas as pd
import pytest

from stock_monitor import machine_selection as machine
from stock_monitor.core import Store


def bars(closes):
    return [dict(date=f'2026-09-{i:02d}', close=close)
            for i, close in enumerate(closes, 1)]


@pytest.fixture(autouse=True)
def board_history(monkeypatch):
    monkeypatch.setattr(
        machine, 'fetch_sector_daily',
        lambda code: bars([100, 99, 100, 101, 102]),
    )


@pytest.mark.parametrize('closes,expected', [
    ([100, 105, 103, 109, 108, 112], True),  # only one consecutive up day
    ([100, 105, 103, 112, 110, 112], True),  # tied highest close
    ([100, 101, 102, 103, 104, 110], False),  # exactly 10%
    ([100, 101, 102, 103, 104, 110.000001], True),
    ([100, 99, 98, 97, 108, 112], False),  # only two rising days
    ([100, 104, 108, 112, 116, 115.999], False),  # tiny negative drawdown
    ([100, 101, 102, 103, 104, 105], False),  # five up days, not enough gain
])
def test_five_day_rule(closes, expected):
    assert machine.calculate_short_trend(bars(closes))['ok'] is expected


@pytest.mark.parametrize('closes', [
    [], [100], [100, 105, 110, 115, 120], [100, 105, None, 110, 115, 120],
    [100, 105, 110, 115, 120, float('inf')],
])
def test_requires_six_valid_closes(closes):
    assert machine.calculate_short_trend(bars(closes)) is None


def test_machine_selection_replaces_streak_rule_and_preserves_other_filters(tmp_path, monkeypatch):
    db = tmp_path / 'data' / 'market.db'
    histories = {
        '000001': bars([100, 105, 103, 109, 108, 112]),  # new rule passes, streak 1
        '000002': bars([100, 101, 102, 103, 104, 105]),  # old rule passes, new fails
        '000003': bars([100, 105, 103, 109, 108, 112]),  # today down
        '300001': bars([100, 105, 103, 109, 108, 112]),  # not main board
        '000004': bars([100, 105, 110, 115, 120]),  # incomplete
        '000005': bars([100, 105, 103, 109, 108, 112]),  # stale history
        '000006': bars([100, 105, 103, 109, 108, 112]),  # request failure
    }
    histories['000005'][-1]['date'] = '2026-09-05'
    store = Store(db)
    store.initialize()
    store.save_stocks(pd.DataFrame([
        dict(trade_date='2026-09-06', code=code, name=code, close=112,
             pct_change=-1 if code == '000003' else 1, amount=100,
             streak=1 if code == '000001' else 5, direction=1)
        for code in histories
    ]))
    store.conn.execute('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
                       ('stock', '000001', '000001', 'old', 'old rule', 1, '{}', 1))
    store.conn.commit()
    store.close()
    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards',
                        lambda kind, *args: {'raw': {'data': {'diff': [
                            dict(f12='BK0001', f14='测试板块', f3=0, f62=100, f164=100)
                        ] if kind == 'industry' else []}}})
    monkeypatch.setattr(machine, 'fetch_sector_constituents',
                        lambda code: pd.DataFrame({'code': list(histories)}))
    requested = []

    def fetch(code):
        requested.append(code)
        if code == '000006':
            raise ValueError('offline')
        return histories[code], '东方财富'

    monkeypatch.setattr(machine, 'fetch_machine_history', fetch)
    result = machine.run_machine_selection(db)
    assert result['stocks'] == 1
    assert result['boards'] == 1
    assert '000003' not in requested and '300001' not in requested
    assert len(result['warnings']) == 3
    with sqlite3.connect(db) as conn:
        selected = conn.execute("SELECT item_code,reason,payload,pinned FROM machine_watchlist WHERE item_type='stock'").fetchall()
        assert selected[0][0] == '000001'
        assert '5日涨幅12.00%' in selected[0][1]
        assert selected[0][3] == 1
        payload = json.loads(selected[0][2])
        assert payload['streak'] == 1
        assert payload['short_trend']['ok']
        cached = conn.execute("SELECT payload FROM detail_cache WHERE ticker='sz000001'").fetchone()
        assert json.loads(cached[0]) == histories['000001']
        board_payload = json.loads(conn.execute(
            "SELECT payload FROM machine_watchlist WHERE item_type='industry'"
        ).fetchone()[0])
        assert board_payload['streak'] == 3
        assert board_payload['history_date'] == '2026-09-05'
        assert board_payload['history_source'] == '东方财富'
        board_cache = conn.execute(
            "SELECT payload,source FROM detail_cache WHERE ticker='90.BK0001'"
        ).fetchone()
        assert json.loads(board_cache[0]) == bars([100, 99, 100, 101, 102])
        assert board_cache[1] == '东方财富'


@pytest.mark.parametrize('all_st', [False, True])
def test_machine_pool_keeps_only_main_board_non_st_stocks(tmp_path, monkeypatch, all_st):
    db = tmp_path / 'market.db'
    normal_stocks = {'000001': '深圳主板', '600001': '上海主板', '002001': '原中小板'}
    stock_names = {
        **{code: 'ST' + name if all_st else name for code, name in normal_stocks.items()},
        '000002': 'ST测试', '600002': '*ST测试', '603001': 'S*ST测试',
        '601001': 'st测试', '605001': '*sT测试',
        '300001': '创业板', '301001': '创业板新股', '688001': '科创板',
        '689001': '科创板存托', '430001': '北交所旧码', '830001': '北交所',
        '920001': '北交所新码',
    }
    store = Store(db)
    store.initialize()
    for date in ('2026-09-05', '2026-09-06'):
        store.save_stocks(pd.DataFrame([
            dict(trade_date=date, code=code, name='旧普通名称' if date.endswith('05') else name,
                 close=112, pct_change=1, amount=100, streak=1, direction=1)
            for code, name in stock_names.items()
        ]))
    # A previously selected/pinned stock now marked ST must also be removed.
    store.conn.execute('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
                       ('stock', '000002', '旧普通名称', 'old', 'old rule', 1, '{}', 1))
    store.conn.commit()
    store.close()
    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards',
                        lambda kind, *args: {'raw': {'data': {'diff': [
                            dict(f12='BK0001', f14='测试行业', f3=0, f62=100, f164=100)
                        ] if kind == 'industry' else []}}})
    monkeypatch.setattr(machine, 'fetch_sector_constituents',
                        lambda code: pd.DataFrame({'code': list(stock_names)}))
    requested = []

    def history(code):
        requested.append(code)
        return bars([100, 105, 103, 109, 108, 112]), '东方财富'

    monkeypatch.setattr(machine, 'fetch_machine_history', history)
    expected = set() if all_st else set(normal_stocks)
    result = machine.run_machine_selection(db)
    assert set(requested) == expected
    assert result['stocks'] == len(expected)
    assert result['boards'] == (1 if expected else 0)
    assert result['warnings'] == []
    with sqlite3.connect(db) as conn:
        assert {row[0] for row in conn.execute(
            "SELECT item_code FROM machine_watchlist WHERE item_type='stock'"
        )} == expected
        assert conn.execute(
            "SELECT COUNT(*) FROM machine_watchlist WHERE item_type<>'stock'"
        ).fetchone()[0] == (1 if expected else 0)


@pytest.mark.parametrize('cache_state', ['missing', 'unrelated', 'malformed'])
def test_rank_15_boards_are_selected_independently_of_display_cache(tmp_path, monkeypatch, cache_state):
    db = tmp_path / 'market.db'
    store = Store(db)
    store.initialize()
    display_cache = {}
    if cache_state != 'missing':
        value = 'not-json' if cache_state == 'malformed' else json.dumps({'items': [
            dict(code='BK9999', name='旧榜单板块', flow_direction='in', net_flow=100)
        ]})
        for kind, period in machine.FLOW_KEYS:
            display_cache[f'fund_flow_{kind}_{period}'] = value
        store.conn.executemany('INSERT INTO app_metadata VALUES (?,?)', display_cache.items())
        store.conn.commit()
    store.save_stocks(pd.DataFrame([
        dict(trade_date='2026-09-06', code='000001', name='测试股票', close=112,
             pct_change=1, amount=100, streak=1, direction=1)
    ]))
    store.close()

    targets = {'industry': 'BK0101', 'concept': 'BK0201'}

    def rankings(kind, period, descending, size):
        assert descending is True and size == 20
        # Only rank 15 overlaps. The other 19 boards differ between periods.
        offset = (1000 if kind == 'industry' else 2000) + period * 100
        rows = [dict(f12=f'BK{offset+i:04d}', f14='其他板块',
                     f3=0, f62=100-i, f164=100-i) for i in range(20)]
        rows[14] = dict(f12=targets[kind], f14='入围' + kind, f3=0, f62=86, f164=86)
        return {'raw': {'data': {'diff': rows}}}

    requested = []

    def members(code):
        requested.append(code)
        return pd.DataFrame({'code': ['000001']})

    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', rankings)
    monkeypatch.setattr(machine, 'fetch_sector_constituents', members)
    monkeypatch.setattr(machine, 'fetch_machine_history',
                        lambda code: (bars([100, 105, 103, 109, 108, 112]), '东方财富'))
    result = machine.run_machine_selection(db)
    assert result['boards'] == 2 and result['stocks'] == 1
    assert result['warnings'] == []
    assert set(requested) == set(targets.values())
    with sqlite3.connect(db) as conn:
        selected = conn.execute(
            "SELECT item_type,item_code,reason FROM machine_watchlist WHERE item_type<>'stock'"
        ).fetchall()
        assert {(kind, code) for kind, code, _ in selected} == set(targets.items())
        assert all('Top20' in reason and '净流入重合' not in reason for _, _, reason in selected)
        payload = json.loads(conn.execute(
            "SELECT payload FROM machine_watchlist WHERE item_type='stock'"
        ).fetchone()[0])
        assert {board['code'] for board in payload['boards']} == set(targets.values())
        assert dict(conn.execute(
            "SELECT key,value FROM app_metadata WHERE key LIKE 'fund_flow_%'"
        )) == display_cache


@pytest.mark.parametrize('today_flow,five_day_flow', [
    (0, 100), (-1, 100), (100, 0), (100, -1),
    (None, 100), (100, '-'), (float('inf'), 100), (100, float('nan')),
])
def test_top20_membership_requires_positive_finite_flow_in_both_periods(
        tmp_path, monkeypatch, today_flow, five_day_flow):
    db = tmp_path / 'market.db'
    store = Store(db)
    store.initialize()
    old = ('stock', '000001', '原股票', 'old', 'old rule', 1, '{}', 1)
    store.conn.execute('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)', old)
    store.conn.commit()
    store.close()
    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards',
                        lambda *args: {'raw': {'data': {'diff': [
                            dict(f12='BK0001', f14='测试板块', f3=0,
                                 f62=today_flow, f164=five_day_flow)
                        ]}}})
    with pytest.raises(ValueError, match='Top20'):
        machine.run_machine_selection(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT * FROM machine_watchlist').fetchall() == [old]


@pytest.mark.parametrize('current_pct,passes', [
    (1, True), (0, True), (-0.01, False), (None, False),
    ('0', False), (float('inf'), False), (float('nan'), False),
])
def test_board_must_not_be_falling_today(tmp_path, monkeypatch, current_pct, passes):
    db = tmp_path / 'market.db'
    store = Store(db)
    store.initialize()
    store.save_stocks(pd.DataFrame([
        dict(trade_date='2026-09-06', code='000001', name='测试股票', close=112,
             pct_change=1, amount=100, streak=1, direction=1)
    ]))
    store.close()

    def rankings(kind, period, *args):
        rows = [] if kind == 'concept' else [
            dict(f12='BK0001', f14='测试板块',
                 f3=current_pct if period == 1 else -99, f62=100, f164=100)
        ]
        return {'raw': {'data': {'diff': rows}}}

    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', rankings)
    requested = []
    monkeypatch.setattr(machine, 'fetch_sector_constituents',
                        lambda code: requested.append(code) or pd.DataFrame({'code': ['000001']}))
    monkeypatch.setattr(machine, 'fetch_machine_history',
                        lambda code: (bars([100, 105, 103, 109, 108, 112]), '东方财富'))
    if passes:
        result = machine.run_machine_selection(db)
        assert result['boards'] == 1 and result['stocks'] == 1
        assert requested == ['BK0001']
        with sqlite3.connect(db) as conn:
            reason = conn.execute(
                "SELECT reason FROM machine_watchlist WHERE item_type='industry'"
            ).fetchone()[0]
        assert '当日未下跌' in reason
    else:
        with pytest.raises(ValueError, match='当日未下跌'):
            machine.run_machine_selection(db)
        assert requested == []


def test_top20_intersection_does_not_mix_board_types_or_include_rank_21(tmp_path, monkeypatch):
    def rankings(kind, period, *args):
        # Rank 1 overlaps only across industry/concept, not within either type.
        first = 'BK0001' if (kind == 'industry') == (period == 1) else 'BK0002'
        offset = (1000 if kind == 'industry' else 2000) + period * 100
        codes = [first, *[f'BK{offset+i:04d}' for i in range(19)], 'BK9999']
        return {'raw': {'data': {'diff': [
            dict(f12=code, f14=code, f3=0, f62=100-i, f164=100-i)
            for i, code in enumerate(codes)
        ]}}}

    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', rankings)
    with pytest.raises(ValueError, match='Top20'):
        machine.run_machine_selection(tmp_path / 'market.db')


def test_machine_history_uses_only_eastmoney(monkeypatch):
    rows = bars([100, 105, 103, 109, 108, 112])
    monkeypatch.setattr(machine, 'fetch_daily', lambda ticker: rows)
    assert machine.fetch_machine_history('000001') == (rows, '东方财富')
    monkeypatch.setattr(machine, 'fetch_daily', lambda ticker: (_ for _ in ()).throw(ValueError('offline')))
    with pytest.raises(ValueError, match='offline'):
        machine.fetch_machine_history('000001')


def test_live_selection_snapshot_and_legacy_pool_replay_without_network(tmp_path, monkeypatch):
    db = tmp_path / 'market.db'
    store = Store(db)
    store.initialize()
    store.save_stocks(pd.DataFrame([
        dict(trade_date='2026-09-06', code='000001', name='测试股票', close=112,
             pct_change=1, amount=100, streak=1, direction=1)
    ]))
    store.close()

    def rankings(kind, period, *args):
        rows = [dict(f12='BK0001', f14='测试板块', f3=0, f62=100, f164=100)]
        return {'raw': {'data': {'diff': rows if kind == 'industry' else []}}}

    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', rankings)
    monkeypatch.setattr(machine, 'fetch_sector_constituents',
                        lambda code: pd.DataFrame({'code': ['000001']}))
    monkeypatch.setattr(machine, 'fetch_machine_history',
                        lambda code: (bars([100, 105, 103, 109, 108, 112]), '东方财富'))

    live = machine.run_machine_selection(db)
    assert live['cache_mode'] == 'live' and live['stocks'] == 1
    with sqlite3.connect(db) as conn:
        snapshot = json.loads(conn.execute(
            'SELECT value FROM app_metadata WHERE key=?',
            (machine.MACHINE_SNAPSHOT_KEY,),
        ).fetchone()[0])
        assert snapshot['trade_date'] == '2026-09-06'
        assert snapshot['version'] == 2
        assert snapshot['members'] == {'BK0001': ['000001']}
        assert list(snapshot['histories']) == ['000001']
        assert list(snapshot['board_histories']) == ['BK0001']
        assert snapshot['board_states']['BK0001']['streak'] == 3

    def no_network(*args, **kwargs):
        raise AssertionError('cached replay must not use the network')

    monkeypatch.setattr(machine.DFCF, 'fund_flow_boards', no_network)
    monkeypatch.setattr(machine, 'fetch_sector_constituents', no_network)
    monkeypatch.setattr(machine, 'fetch_machine_history', no_network)
    monkeypatch.setattr(machine, 'fetch_sector_daily', no_network)
    replay = machine.run_machine_selection(db, use_cached=True)
    assert replay['cached'] is True and replay['cache_mode'] == 'snapshot'
    assert replay['boards'] == 1 and replay['stocks'] == 1

    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM app_metadata WHERE key=?', (machine.MACHINE_SNAPSHOT_KEY,))
        conn.commit()
    legacy = machine.run_machine_selection(db, use_cached=True)
    assert legacy['cached'] is True and legacy['cache_mode'] == 'legacy'
    assert legacy['boards'] == 1 and legacy['stocks'] == 1
    assert '下一次交易日机选后将支持完整候选重筛' in legacy['message']
    with sqlite3.connect(db) as conn:
        payload = json.loads(conn.execute(
            "SELECT payload FROM machine_watchlist WHERE item_type='industry'"
        ).fetchone()[0])
    assert payload['streak'] == 3
    assert payload['history_date'] == '2026-09-05'


def test_corrupt_replay_snapshot_preserves_existing_pool(tmp_path):
    db = tmp_path / 'market.db'
    old = ('stock', '000001', '原股票', 'old', 'old rule', 1, '{}', 1)
    store = Store(db)
    store.initialize()
    store.conn.execute('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)', old)
    store.conn.execute('INSERT INTO app_metadata VALUES (?,?)',
                       (machine.MACHINE_SNAPSHOT_KEY, 'not-json'))
    store.conn.commit()
    store.close()

    with pytest.raises(machine.MachineSelectionDataError, match='快照损坏'):
        machine.run_machine_selection(db, use_cached=True)
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT * FROM machine_watchlist').fetchall() == [old]


def test_candidate_keys_require_all_three_slots_for_two_trade_days(tmp_path):
    db = tmp_path / 'market.db'
    stable_board = (
        'industry', 'BK0001', '稳定板块', '2026-09-30T15:30:00+08:00',
        'rule', 2, json.dumps({'signals': ['rule'], 'streak': 2}), 0,
    )
    stable_stock = (
        'stock', '000001', '稳定个股', '2026-09-30T15:30:00+08:00',
        'rule', 2, json.dumps({'boards': [{'code': 'BK0001', 'name': '稳定板块'}]}), 0,
    )
    intermittent = (
        'concept', 'BK0002', '间歇板块', '2026-09-30T15:30:00+08:00',
        'rule', 1, '{}', 0,
    )

    for trade_date in ('2026-09-29', '2026-09-30'):
        slots = machine.MACHINE_SELECTION_SLOTS
        if trade_date == '2026-09-30':
            slots = slots[:2]
        for slot in slots:
            store = Store(db)
            store.initialize()
            with store.conn:
                store.conn.execute('DELETE FROM machine_watchlist')
                rows = [stable_board, stable_stock]
                if not (trade_date == '2026-09-29' and slot == '14:00'):
                    rows.append(intermittent)
                store.conn.executemany(
                    'INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)', rows
                )
            store.close()
            machine.record_machine_selection_snapshot(db, trade_date, slot)

    with sqlite3.connect(db) as conn:
        eligible, status = machine.candidate_watchlist_keys(conn)
    assert eligible == set()
    assert status['ready'] is False
    assert status['required_snapshots'] == 6

    store = Store(db)
    store.initialize()
    with store.conn:
        store.conn.execute('DELETE FROM machine_watchlist')
        store.conn.executemany(
            'INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
            [stable_board, stable_stock],
        )
    store.close()
    machine.record_machine_selection_snapshot(db, '2026-09-30', '15:30')

    with sqlite3.connect(db) as conn:
        eligible, status = machine.candidate_watchlist_keys(conn)
        run_count = conn.execute('SELECT COUNT(*) FROM machine_selection_runs').fetchone()[0]
        history_count = conn.execute(
            'SELECT COUNT(*) FROM machine_selection_history'
        ).fetchone()[0]
    assert eligible == {('industry', 'BK0001'), ('stock', '000001')}
    assert status['ready'] is True
    assert status['complete_trade_dates'] == ['2026-09-29', '2026-09-30']
    assert run_count == 6
    assert history_count == 16
