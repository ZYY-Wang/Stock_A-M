"""Daily rule-based board and stock selection for the machine watchlist."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import math
from pathlib import Path
import re
import sys

from .core import Store
from .details import (calculate_history_streak, fetch_daily, fetch_sector_daily,
                      initialize_detail_cache, sector_symbol, symbol)
from .sectors import fetch_sector_constituents
from . import DFCF


FLOW_KEYS = (('industry', 1), ('industry', 5), ('concept', 1), ('concept', 5))
MACHINE_RETRY_SECONDS = 600
MACHINE_SNAPSHOT_KEY = 'machine_selection_replay_snapshot'
MACHINE_SELECTION_SLOTS = ('10:30', '14:00', '15:30')
CANDIDATE_TRADE_DAYS = 2

class MachineSelectionDataError(ValueError):
    """Required selection data is unavailable; preserve the previous pool."""


def claim_machine_selection_attempt(conn, slot_key, now):
    """Share a five-minute failed-attempt cooldown across service restarts."""
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        values = dict(conn.execute(
            "SELECT key,value FROM app_metadata WHERE key IN "
            "('machine_selection_run_slot','machine_selection_attempt_slot','machine_selection_attempt_at')"
        ))
        if values.get('machine_selection_run_slot') == slot_key:
            return False
        if values.get('machine_selection_attempt_slot') == slot_key:
            try:
                last = datetime.fromisoformat(values['machine_selection_attempt_at'])
                if (now - last).total_seconds() < MACHINE_RETRY_SECONDS:
                    return False
            except (KeyError, TypeError, ValueError):
                pass
        conn.executemany('INSERT OR REPLACE INTO app_metadata VALUES (?,?)', [
            ('machine_selection_attempt_slot', slot_key),
            ('machine_selection_attempt_at', now.isoformat()),
        ])
    return True


def record_machine_selection_snapshot(
        db_path: Path, trade_date: str, slot: str, completed_at: str | None = None):
    """Persist one successful scheduled machine-selection pool."""
    if slot not in MACHINE_SELECTION_SLOTS:
        raise ValueError(f'未知机选时段: {slot}')
    completed_at = completed_at or datetime.now().astimezone().isoformat(timespec='seconds')
    store = Store(db_path)
    try:
        store.initialize()
        rows = store.conn.execute(
            '''SELECT item_type,item_code,item_name,selected_at,reason,score,payload,pinned
               FROM machine_watchlist ORDER BY item_type,item_code'''
        ).fetchall()
        board_count = sum(row[0] != 'stock' for row in rows)
        stock_count = sum(row[0] == 'stock' for row in rows)
        with store.conn:
            store.conn.execute(
                'DELETE FROM machine_selection_history WHERE trade_date=? AND slot=?',
                (trade_date, slot),
            )
            store.conn.executemany(
                'INSERT INTO machine_selection_history VALUES (?,?,?,?,?,?,?,?,?,?)',
                ((trade_date, slot, *tuple(row)) for row in rows),
            )
            store.conn.execute(
                '''INSERT OR REPLACE INTO machine_selection_runs
                   (trade_date,slot,completed_at,board_count,stock_count)
                   VALUES (?,?,?,?,?)''',
                (trade_date, slot, completed_at, board_count, stock_count),
            )
        return {
            'trade_date': trade_date, 'slot': slot, 'completed_at': completed_at,
            'boards': board_count, 'stocks': stock_count,
        }
    finally:
        store.close()


def candidate_watchlist_keys(conn, trade_days: int = CANDIDATE_TRADE_DAYS):
    """Return current-item keys seen in every slot of the latest complete trade days."""
    rows = conn.execute(
        '''SELECT trade_date,slot,completed_at,board_count,stock_count
           FROM machine_selection_runs ORDER BY trade_date DESC,slot DESC'''
    ).fetchall()
    slots_by_date = {}
    latest_completed_at = None
    for row in rows:
        trade_date, slot = row[0], row[1]
        slots_by_date.setdefault(trade_date, set()).add(slot)
        if latest_completed_at is None or row[2] > latest_completed_at:
            latest_completed_at = row[2]
    required_slots = set(MACHINE_SELECTION_SLOTS)
    complete_dates = [
        value for value in sorted(slots_by_date, reverse=True)
        if required_slots.issubset(slots_by_date[value])
    ][:trade_days]
    eligible = set()
    required_snapshots = trade_days * len(MACHINE_SELECTION_SLOTS)
    if len(complete_dates) == trade_days:
        placeholders = ','.join('?' for _ in complete_dates)
        params = [*complete_dates, *MACHINE_SELECTION_SLOTS, required_snapshots]
        eligible = {
            (row[0], row[1])
            for row in conn.execute(
                f'''SELECT item_type,item_code
                    FROM machine_selection_history
                    WHERE trade_date IN ({placeholders})
                      AND slot IN ({','.join('?' for _ in MACHINE_SELECTION_SLOTS)})
                    GROUP BY item_type,item_code
                    HAVING COUNT(DISTINCT trade_date || '|' || slot)=?''',
                params,
            )
        }
    observed_dates = sorted(slots_by_date, reverse=True)[:trade_days]
    coverage = [
        {
            'trade_date': value,
            'slots': [slot for slot in MACHINE_SELECTION_SLOTS
                      if slot in slots_by_date[value]],
            'complete': required_slots.issubset(slots_by_date[value]),
        }
        for value in observed_dates
    ]
    ready = len(complete_dates) == trade_days
    status = {
        'ready': ready,
        'required_trade_days': trade_days,
        'required_slots': list(MACHINE_SELECTION_SLOTS),
        'required_snapshots': required_snapshots,
        'complete_trade_dates': sorted(complete_dates),
        'observed_dates': coverage,
        'latest_completed_at': latest_completed_at,
        'message': (
            f"按 {complete_dates[-1]}、{complete_dates[0]} 共 {required_snapshots} 个时段交集筛选"
            if ready else
            f'历史数据不足：需要 {trade_days} 个交易日均完成 '
            + ' / '.join(MACHINE_SELECTION_SLOTS)
        ),
    }
    return eligible, status


def _main_board(code: str) -> bool:
    return (len(code) == 6 and code.isdigit()
            and not code.startswith(('300', '301', '688', '689', '4', '8', '92')))


def calculate_short_trend(rows):
    """Match the detail page's five trading-day adjusted-close calculation."""
    tail = []
    for row in reversed(rows):
        try:
            close = float(row['close'])
            date = row['date']
            if (not math.isfinite(close) or close <= 0
                    or not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date)
                    or (tail and date >= tail[0]['date'])):
                break
        except (KeyError, TypeError, ValueError):
            break
        tail.insert(0, {'date': date, 'close': close})
        if len(tail) == 6:
            break
    if len(tail) != 6:
        return None
    closes = [row['close'] for row in tail]
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = (closes[-1] / closes[0] - 1) * 100
    drawdown = (closes[-1] / max(closes[1:]) - 1) * 100
    up = sum(change > 0 for change in changes)
    return {'return_pct': gain, 'up': up, 'down': sum(change < 0 for change in changes),
            'flat': sum(change == 0 for change in changes), 'drawdown_pct': drawdown,
            'end_date': tail[-1]['date'],
            'ok': gain - 10 > sys.float_info.epsilon * max(10, abs(gain)) * 8
                  and up >= 3 and drawdown >= 0}


def fetch_machine_history(code):
    """Refresh the same qfq history used by stock details for each selection run."""
    return fetch_daily(symbol(code)), '东方财富'


def _board_history_state(history, source):
    return {
        'streak': calculate_history_streak(history) if history else None,
        'history_date': history[-1].get('date') if history else None,
        'history_source': source if history else None,
    }


def _load_replay_snapshot(store):
    row = store.conn.execute(
        'SELECT value FROM app_metadata WHERE key=?', (MACHINE_SNAPSHOT_KEY,)
    ).fetchone()
    if not row:
        return None
    try:
        snapshot = json.loads(row[0])
        if snapshot.get('version') not in (1, 2) or not snapshot.get('trade_date'):
            raise ValueError
        top20 = {}
        for kind, period in FLOW_KEYS:
            rows = snapshot['top20'][f'{kind}:{period}']
            if not isinstance(rows, list):
                raise ValueError
            flow_field = 'f62' if period == 1 else 'f164'
            top20[(kind, period)] = {
                str(item.get('f12')): item for item in rows
                if isinstance(item, dict)
                and str(item.get('f12') or '').startswith('BK')
                and isinstance(item.get(flow_field), (int, float))
                and math.isfinite(item[flow_field]) and item[flow_field] > 0
            }
        members = {
            str(code): {str(value).zfill(6) for value in values}
            for code, values in snapshot['members'].items()
            if isinstance(values, list)
        }
        histories = {
            str(code): rows for code, rows in snapshot['histories'].items()
            if isinstance(rows, list)
        }
        board_histories = {
            str(code): rows for code, rows in snapshot.get('board_histories', {}).items()
            if isinstance(rows, list)
        }
        board_states = {
            str(code): state for code, state in snapshot.get('board_states', {}).items()
            if isinstance(state, dict)
        }
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MachineSelectionDataError(
            '最近交易日机选快照损坏，已保留上次机选结果；请在交易日重新机选'
        ) from exc
    return {
        'trade_date': snapshot['trade_date'],
        'top20': top20,
        'members': members,
        'histories': histories,
        'board_histories': board_histories,
        'board_states': board_states,
    }


def _revalidate_legacy_selection(store, now):
    """Conservatively re-check selected rows until a full replay snapshot exists."""
    latest_date = store.conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
    rows = store.conn.execute(
        'SELECT item_type,item_code,item_name,selected_at,reason,score,payload,pinned '
        'FROM machine_watchlist'
    ).fetchall()
    if not latest_date or not rows:
        raise MachineSelectionDataError(
            '尚无可用于非交易日机选的最近交易日缓存，已保留上次机选结果'
        )
    initialize_detail_cache(store.conn)
    board_rows = {(row[0], row[1]): row for row in rows if row[0] != 'stock'}
    stock_records = []
    selected_board_keys = set()
    for row in rows:
        if row[0] != 'stock' or not _main_board(row[1]):
            continue
        current = store.conn.execute(
            'SELECT name,pct_change FROM stock_daily WHERE trade_date=? AND code=?',
            (latest_date, row[1]),
        ).fetchone()
        if (not current or current[1] is None or not math.isfinite(current[1])
                or current[1] <= 0 or 'ST' in str(current[0] or '').upper()):
            continue
        try:
            payload = json.loads(row[6] or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        boards = [
            board for board in payload.get('boards', [])
            if isinstance(board, dict) and board.get('code')
        ]
        if not boards:
            continue
        cached = store.conn.execute(
            'SELECT payload FROM detail_cache WHERE ticker=?', (symbol(row[1]),)
        ).fetchone()
        history = None
        trend = None
        if cached:
            try:
                history = json.loads(cached[0])
                trend = calculate_short_trend(history)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        if not trend:
            trend = payload.get('short_trend')
        if (not isinstance(trend, dict) or not trend.get('ok')
                or trend.get('end_date') != latest_date):
            continue
        streak = calculate_history_streak(history) if history else payload.get('streak', row[5])
        names = [board.get('name') or board['code'] for board in boards]
        reason = (f"5日涨幅{trend['return_pct']:.2f}% · {trend['up']}涨 · "
                  f"距5日最高收盘{trend['drawdown_pct']:.2f}% · 今日上涨 · " + '、'.join(names[:3]))
        stock_records.append((
            'stock', row[1], current[0], now, reason, streak,
            json.dumps({'boards': boards, 'streak': streak, 'short_trend': trend},
                       ensure_ascii=False),
            row[7],
        ))
        for board in boards:
            for key in board_rows:
                if key[1] == board['code']:
                    selected_board_keys.add(key)
    if not stock_records:
        raise MachineSelectionDataError(
            '最近交易日缓存不足以完成机选复核，已保留上次机选结果；请在交易日重新机选'
        )
    board_records = []
    for key, row in board_rows.items():
        if key not in selected_board_keys:
            continue
        try:
            payload = json.loads(row[6] or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        cached = store.conn.execute(
            'SELECT payload,source FROM detail_cache WHERE ticker=?',
            (sector_symbol(row[1]),),
        ).fetchone()
        if cached:
            try:
                state = _board_history_state(json.loads(cached[0]), cached[1])
            except (TypeError, ValueError, json.JSONDecodeError):
                state = _board_history_state([], None)
        else:
            state = {
                'streak': payload.get('streak'),
                'history_date': payload.get('history_date'),
                'history_source': payload.get('history_source'),
            }
        payload = {'signals': payload.get('signals', row[4].split('、')), **state}
        board_records.append((
            row[0], row[1], row[2], now, row[4], row[5],
            json.dumps(payload, ensure_ascii=False), row[7],
        ))
    summary = {
        'boards': len(board_records), 'stocks': len(stock_records), 'warnings': [],
        'cache_mode': 'legacy',
    }
    with store.conn:
        store.conn.execute('DELETE FROM machine_watchlist')
        store.conn.executemany(
            'INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)',
            [*board_records, *stock_records],
        )
        store.conn.executemany('INSERT OR REPLACE INTO app_metadata VALUES (?,?)', (
            ('machine_selection_updated_at', now),
            ('machine_selection_trade_date', latest_date),
            ('machine_selection_summary', json.dumps(summary, ensure_ascii=False)),
        ))
    return {
        'ok': True, 'updated_at': now, 'trade_date': latest_date,
        'boards': len(board_records), 'stocks': len(stock_records), 'warnings': [],
        'cached': True, 'cache_mode': 'legacy',
        'message': (f'已使用最近交易日 {latest_date} 缓存复核机选：'
                    f'板块 {len(board_records)} · 个股 {len(stock_records)}；'
                    '下一次交易日机选后将支持完整候选重筛'),
    }


def refresh_machine_board_quotes(db_path: Path) -> dict:
    """Fetch and persist live quotes for every currently selected machine board."""
    if not db_path.exists():
        return {'ok': True, 'boards': 0, 'warnings': []}
    store = Store(db_path)
    try:
        store.initialize()
        codes = [row[0] for row in store.conn.execute(
            "SELECT item_code FROM machine_watchlist WHERE item_type<>'stock' ORDER BY item_code"
        )]
        if not codes:
            return {'ok': True, 'boards': 0, 'warnings': []}
        items = []
        warnings = []
        for offset in range(0, len(codes), 50):
            chunk = codes[offset:offset + 50]
            try:
                response = DFCF.quotes(['90.' + code for code in chunk])
                rows = response['raw']['data'].get('diff') or []
                for row in rows:
                    code = row.get('f12')
                    if code in chunk:
                        stamp = row.get('f124')
                        quote_time = (datetime.fromtimestamp(stamp).astimezone().isoformat(timespec='seconds')
                                      if isinstance(stamp, (int, float)) and stamp > 0 else None)
                        items.append({'code': code, 'name': row.get('f14'),
                                      'close': row.get('f2'), 'pct_change': row.get('f3'),
                                      'quote_time': quote_time})
                returned = {item['code'] for item in items}
                missing = [code for code in chunk if code not in returned]
                if missing:
                    warnings.append('部分机选板块未返回行情：' + '、'.join(missing))
            except Exception as exc:
                warnings.append(f'机选板块行情批量读取失败：{type(exc).__name__}')
        if items:
            fetched_at = datetime.now().astimezone().isoformat(timespec='seconds')
            store.set_metadata('machine_board_quotes', json.dumps(
                {'fetched_at': fetched_at, 'items': items}, ensure_ascii=False
            ))
        return {'ok': not warnings, 'boards': len(items), 'warnings': warnings}
    finally:
        store.close()


def run_machine_selection(db_path: Path, use_cached: bool = False) -> dict:
    """Select non-falling boards from each type's positive-flow Top20 overlap."""
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    store = Store(db_path)
    try:
        store.initialize()
        replay = _load_replay_snapshot(store) if use_cached else None
        if use_cached and replay is None:
            return _revalidate_legacy_selection(store, now)
        boards = {}
        warnings = []
        if replay:
            top20 = replay['top20']
        else:
            top20 = {}
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {
                    pool.submit(DFCF.fund_flow_boards, kind, period, True, 20): (kind, period)
                    for kind, period in FLOW_KEYS
                }
                for future in as_completed(futures):
                    key = futures[future]
                    try:
                        rows = future.result()['raw']['data'].get('diff') or []
                        flow_field = 'f62' if key[1] == 1 else 'f164'
                        top20[key] = {str(row.get('f12')): row for row in rows[:20]
                                      if str(row.get('f12') or '').startswith('BK')
                                      and isinstance(row.get(flow_field), (int, float))
                                      and math.isfinite(row[flow_field]) and row[flow_field] > 0}
                    except Exception:
                        warnings.append(
                            f"{'行业' if key[0]=='industry' else '概念'}{key[1]}日Top20读取失败"
                        )
            if len(top20) != len(FLOW_KEYS):
                raise MachineSelectionDataError(
                    '东方财富板块资金流读取失败，已保留上次机选结果：' + '；'.join(warnings))
        for kind in ('industry', 'concept'):
            today_top = top20.get((kind, 1), {})
            five_day_top = top20.get((kind, 5), {})
            label = ('行业' if kind == 'industry' else '概念') + '今日/5日主力净流入Top20重合'
            for code in sorted(today_top.keys() & five_day_top.keys()):
                item = today_top[code]
                current_pct = item.get('f3')
                if (not isinstance(current_pct, (int, float))
                        or not math.isfinite(current_pct) or current_pct < 0):
                    continue
                boards[code] = {'code': code, 'name': item.get('f14') or code,
                                'kind': kind, 'labels': [label, '当日未下跌']}

        if not boards:
            raise ValueError(
                '没有同时进入今日/5日主力净流入Top20、两个周期净流入均为正且当日未下跌的板块')

        board_histories = {}
        board_cache_updates = []
        initialize_detail_cache(store.conn)
        if replay:
            for code, board in boards.items():
                history = replay['board_histories'].get(code)
                saved_state = replay['board_states'].get(code, {})
                source = saved_state.get('history_source') or '东方财富'
                if history:
                    board_histories[code] = history
                    state = _board_history_state(history, source)
                    board_cache_updates.append(
                        (sector_symbol(code), json.dumps(history), now, now, source)
                    )
                else:
                    state = {
                        'streak': saved_state.get('streak'),
                        'history_date': saved_state.get('history_date'),
                        'history_source': saved_state.get('history_source'),
                    }
                board.update(state)
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(boards))) as pool:
                futures = {pool.submit(fetch_sector_daily, code): code for code in boards}
                for future in as_completed(futures):
                    code = futures[future]
                    try:
                        history = future.result()
                        source = '东方财富'
                        board_histories[code] = history
                        boards[code].update(_board_history_state(history, source))
                        board_cache_updates.append(
                            (sector_symbol(code), json.dumps(history), now, now, source)
                        )
                    except Exception:
                        boards[code].update(_board_history_state([], None))
                        warnings.append(
                            f"{boards[code]['name']}连续表现更新失败，标记为未知"
                        )
        with store.conn:
            store.conn.executemany(
                """INSERT OR REPLACE INTO detail_cache
                   (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)""",
                board_cache_updates,
            )

        if replay:
            members = {
                code: replay['members'][code] for code in boards
                if code in replay['members']
            }
            if len(members) != len(boards):
                raise MachineSelectionDataError(
                    '最近交易日机选快照缺少板块成分，已保留上次机选结果；请在交易日重新机选'
                )
        else:
            members = {}
            with ThreadPoolExecutor(max_workers=min(6, len(boards))) as pool:
                futures = {pool.submit(fetch_sector_constituents, code): code for code in boards}
                for future in as_completed(futures):
                    code = futures[future]
                    try:
                        frame = future.result()
                        members[code] = {str(value).removesuffix('.0').zfill(6)
                                         for value in frame.get('code', [])}
                    except Exception:
                        warnings.append(f"{boards[code]['name']}成分股读取失败")

        latest_date = (replay['trade_date'] if replay else
                       store.conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0])
        stored_latest_date = store.conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
        if replay and latest_date != stored_latest_date:
            raise MachineSelectionDataError(
                f'机选快照日期{latest_date}不是最近交易日{stored_latest_date}，'
                '已保留上次机选结果；请在交易日重新机选'
            )
        stocks = {}
        if latest_date:
            candidates = set().union(*members.values()) if members else set()
            candidate_rows = {}
            for code in candidates:
                if not _main_board(code):
                    continue
                row = store.conn.execute(
                    'SELECT name,close,pct_change,streak FROM stock_daily WHERE trade_date=? AND code=?',
                    (latest_date, code),
                ).fetchone()
                if not row or row[2] is None or not math.isfinite(row[2]) or row[2] <= 0:
                    continue
                if 'ST' in str(row[0] or '').upper():
                    continue
                candidate_rows[code] = row
            histories = {}
            cache_updates = []
            initialize_detail_cache(store.conn)
            if replay:
                for code in candidate_rows:
                    history = replay['histories'].get(code)
                    trend = calculate_short_trend(history) if history else None
                    if trend and trend['end_date'] == latest_date:
                        histories[code] = (history, trend)
            elif candidate_rows:
                with ThreadPoolExecutor(max_workers=min(6, len(candidate_rows))) as pool:
                    futures = {pool.submit(fetch_machine_history, code): code for code in candidate_rows}
                    for future in as_completed(futures):
                        code = futures[future]
                        try:
                            history, source = future.result()
                            trend = calculate_short_trend(history)
                            if not trend or trend['end_date'] != latest_date:
                                warnings.append(f'{code}缺少截至{latest_date}的完整5日日线，未入池')
                                continue
                            histories[code] = (history, trend)
                            fetched_at = datetime.now().astimezone().isoformat(timespec='seconds')
                            cache_updates.append(
                                (symbol(code), json.dumps(history), fetched_at, fetched_at, source))
                        except Exception:
                            warnings.append(f'{code}东方财富机选日线读取失败，未入池')
            # Do not hold a SQLite write lock during network requests.
            with store.conn:
                store.conn.executemany(
                    """INSERT OR REPLACE INTO detail_cache
                       (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)""",
                    cache_updates,
                )
            for code, row in candidate_rows.items():
                if code not in histories:
                    continue
                history, trend = histories[code]
                if not trend['ok']:
                    continue
                streak = calculate_history_streak(history)
                stock_boards = sorted(
                    [boards[board_code] for board_code, codes in members.items() if code in codes],
                    key=lambda board: board['code'],
                )
                stocks[code] = {'name': row[0], 'streak': streak, 'short_trend': trend,
                                'boards': [{'code': board['code'], 'name': board['name']}
                                           for board in stock_boards]}

        old_pins = {(row[0], row[1]): row[2] for row in store.conn.execute(
            'SELECT item_type,item_code,pinned FROM machine_watchlist'
        )}
        selected_board_codes = {
            board['code'] for stock in stocks.values() for board in stock['boards']
        }
        selected_boards = [board for code, board in boards.items() if code in selected_board_codes]
        records = []
        for board in selected_boards:
            records.append((board['kind'], board['code'], board['name'], now,
                            '、'.join(board['labels']), len(board['labels']),
                            json.dumps({
                                'signals': board['labels'],
                                'streak': board.get('streak'),
                                'history_date': board.get('history_date'),
                                'history_source': board.get('history_source'),
                            }, ensure_ascii=False),
                            old_pins.get((board['kind'], board['code']), 0)))
        for code, stock in stocks.items():
            names = [board['name'] for board in stock['boards']]
            trend = stock['short_trend']
            reason = (f"5日涨幅{trend['return_pct']:.2f}% · {trend['up']}涨 · "
                      f"距5日最高收盘{trend['drawdown_pct']:.2f}% · 今日上涨 · " + '、'.join(names[:3]))
            records.append(('stock', code, stock['name'], now, reason, stock['streak'],
                            json.dumps({'boards': stock['boards'], 'streak': stock['streak'],
                                        'short_trend': trend}, ensure_ascii=False),
                            old_pins.get(('stock', code), 0)))
        cache_mode = 'snapshot' if replay else 'live'
        summary = {
            'boards': len(selected_boards), 'stocks': len(stocks),
            'warnings': warnings, 'cache_mode': cache_mode,
        }
        metadata = {
            'machine_selection_updated_at': now,
            'machine_selection_trade_date': latest_date or '',
            'machine_selection_summary': json.dumps(summary, ensure_ascii=False),
        }
        if not replay and latest_date:
            metadata[MACHINE_SNAPSHOT_KEY] = json.dumps({
                'version': 2,
                'captured_at': now,
                'trade_date': latest_date,
                'top20': {
                    f'{kind}:{period}': list(top20[(kind, period)].values())
                    for kind, period in FLOW_KEYS
                },
                'members': {code: sorted(values) for code, values in members.items()},
                'histories': {
                    code: [
                        {key: row.get(key) for key in ('date', 'close', 'pct_change')}
                        for row in history if isinstance(row, dict)
                    ]
                    for code, (history, _trend) in histories.items()
                },
                'board_histories': {
                    code: [
                        {key: row.get(key) for key in ('date', 'close', 'pct_change')}
                        for row in history if isinstance(row, dict)
                    ]
                    for code, history in board_histories.items()
                },
                'board_states': {
                    code: {
                        'streak': board.get('streak'),
                        'history_date': board.get('history_date'),
                        'history_source': board.get('history_source'),
                    }
                    for code, board in boards.items()
                },
            }, ensure_ascii=False)
        with store.conn:
            store.conn.execute('DELETE FROM machine_watchlist')
            store.conn.executemany('INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)', records)
            store.conn.executemany('INSERT OR REPLACE INTO app_metadata VALUES (?,?)', metadata.items())
        result = {
            'ok': True, 'updated_at': now, 'trade_date': latest_date,
            'boards': len(selected_boards), 'stocks': len(stocks), 'warnings': warnings,
            'cached': bool(replay), 'cache_mode': cache_mode,
        }
        if replay:
            result['message'] = (
                f'已使用最近交易日 {latest_date} 完整缓存重新机选：'
                f'板块 {len(selected_boards)} · 个股 {len(stocks)}'
            )
        return result
    finally:
        store.close()
