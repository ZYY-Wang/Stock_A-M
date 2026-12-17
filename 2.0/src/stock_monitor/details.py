"""On-demand, bounded daily-price cache; no company documents are downloaded."""
import json
import math
import re
import sqlite3
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

import requests
from fastapi import HTTPException

from . import DFCF


def initialize_detail_cache(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS detail_cache (ticker TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at TEXT NOT NULL, accessed_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT '东方财富')")
    columns = {row[1] for row in conn.execute('PRAGMA table_info(detail_cache)')}
    if 'source' not in columns:
        conn.execute("ALTER TABLE detail_cache ADD COLUMN source TEXT NOT NULL DEFAULT '未知旧缓存'")


def history_with_snapshot(rows, trade_date=None, pct_change=None):
    """Return history with the latest market snapshot applied to its trading day."""
    result = [dict(row) for row in rows]
    if not trade_date or pct_change is None or not math.isfinite(float(pct_change)):
        return result
    latest = {'date': str(trade_date), 'pct_change': float(pct_change)}
    if result and result[-1].get('date') == latest['date']:
        result[-1].update(latest)
    elif not result or str(result[-1].get('date', '')) < latest['date']:
        result.append(latest)
    return result


def calculate_history_streak(rows):
    """Calculate consecutive up/down trading days from historical daily bars."""
    changes = []
    previous_close = None
    for row in rows:
        change = row.get('pct_change')
        if change is None and previous_close not in (None, 0) and row.get('close') is not None:
            change = (float(row['close']) / previous_close - 1) * 100
        try:
            changes.append(float(change) if change is not None and math.isfinite(float(change)) else None)
        except (TypeError, ValueError):
            changes.append(None)
        try:
            previous_close = float(row['close']) if row.get('close') is not None else previous_close
        except (TypeError, ValueError):
            pass
    if not changes or changes[-1] is None or changes[-1] == 0:
        return 0
    direction = 1 if changes[-1] > 0 else -1
    count = 0
    for change in reversed(changes):
        if change is None or change == 0 or (1 if change > 0 else -1) != direction:
            break
        count += 1
    return direction * count


def refresh_watchlist_histories(db_path: Path):
    """Refresh each watched stock's DFCF history at most once per calendar day."""
    if not db_path.exists():
        return []
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    today = now[:10]
    with sqlite3.connect(db_path) as conn:
        initialize_detail_cache(conn)
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watchlist'"
        ).fetchone():
            conn.commit()
            return []
        tickers = [symbol(row[0]) for row in conn.execute(
            "SELECT item_code FROM watchlist WHERE item_type='stock' ORDER BY item_code"
        )]
        fresh = {row[0] for row in conn.execute(
            "SELECT ticker FROM detail_cache WHERE substr(fetched_at,1,10)=?", (today,)
        )}
        conn.commit()
    pending = [ticker for ticker in tickers if ticker not in fresh]
    if not pending:
        return []
    warnings = []
    results = {}
    with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
        futures = {pool.submit(fetch_daily, ticker): ticker for ticker in pending}
        for future in as_completed(futures):
            ticker = futures[future]
            try:
                results[ticker] = (future.result(), '东方财富')
            except Exception:
                warnings.append(f'{ticker[2:]} 东方财富日线更新失败，保留已有缓存')
    with sqlite3.connect(db_path) as conn:
        initialize_detail_cache(conn)
        conn.executemany(
            '''INSERT OR REPLACE INTO detail_cache
               (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)''',
            [(ticker, json.dumps(rows), now, now, source)
             for ticker, (rows, source) in results.items()],
        )
        conn.commit()
    return warnings


def refresh_watchlist_sector_histories(db_path: Path):
    """Refresh watched board histories once daily for detail analysis and streaks."""
    if not db_path.exists():
        return []
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    today = now[:10]
    with sqlite3.connect(db_path) as conn:
        initialize_detail_cache(conn)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watchlist'").fetchone():
            return []
        items = [tuple(row) for row in conn.execute(
            "SELECT item_code,item_name,item_type FROM watchlist WHERE item_type<>'stock' AND item_code GLOB 'BK[0-9][0-9][0-9][0-9]'"
        )]
        fresh = {row[0] for row in conn.execute(
            "SELECT ticker FROM detail_cache WHERE ticker LIKE '90.BK%' AND substr(fetched_at,1,10)=?", (today,)
        )}
    pending = [item for item in items if '90.' + item[0] not in fresh]
    if not pending:
        return []

    def fetch(item):
        code, _, _ = item
        return fetch_sector_daily(code), '东方财富'

    results = {}
    warnings = []
    with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
        futures = {pool.submit(fetch, item): item for item in pending}
        for future in as_completed(futures):
            code, name, _ = futures[future]
            try:
                rows, source = future.result()
                results['90.' + code] = (rows, source)
            except Exception:
                warnings.append(f'{name}东方财富板块日线更新失败，保留已有缓存')
    with sqlite3.connect(db_path) as conn:
        initialize_detail_cache(conn)
        conn.executemany(
            '''INSERT OR REPLACE INTO detail_cache
               (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)''',
            [(ticker, json.dumps(rows), now, now, source)
             for ticker, (rows, source) in results.items()],
        )
        conn.commit()
    return warnings


def symbol(code):
    if not re.fullmatch(r'[0-9]{6}', code):
        raise HTTPException(422, '股票代码须为6位数字')
    return ('sh' if code.startswith('6') else 'bj' if code.startswith(('4', '8', '92')) else 'sz') + code


def sector_symbol(code):
    if not re.fullmatch(r'BK[0-9]{4}', code):
        raise HTTPException(422, '板块代码格式无效')
    return '90.' + code


def eastmoney_secid(code):
    symbol(code)
    return ('1.' if code.startswith('6') else '0.') + code


def fetch_quote(code):
    response = DFCF.quote(eastmoney_secid(code))
    data = response['raw']['data']
    def number(field):
        value = data.get(field)
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None
    if number('f43') is None:
        raise ValueError('东方财富未返回有效个股行情')
    stamp = data.get('f86')
    quote_time = datetime.fromtimestamp(stamp).astimezone().isoformat(timespec='seconds') if isinstance(stamp, (int, float)) else None
    return {'close': number('f43'), 'pct_change': number('f170'), 'amount': number('f48'),
            'volume_ratio': number('f10'), 'turnover': number('f168'), 'market_cap': number('f116'),
            'float_market_cap': number('f117'), 'pe': number('f162'), 'pb': number('f167'),
            'high': number('f44'), 'low': number('f45'), 'open': number('f46'),
            'prev_close': number('f60'), 'amplitude': number('f171'), 'quote_time': quote_time}


def fetch_daily(ticker):
    code = ticker[2:]
    secid = ('1.' if ticker.startswith('sh') else '0.') + code
    start = (datetime.now() - timedelta(days=800)).strftime('%Y%m%d')
    response = DFCF.history(secid, start, '20500101', adjust=1)
    rows = response['raw']['data'].get('klines') or []
    result = []
    for row in rows:
        parts = row.split(',')
        if len(parts) < 11:
            continue
        date = datetime.strptime(parts[0], '%Y-%m-%d').date().isoformat()
        values = [float(v) for v in parts[1:11]]
        if all(math.isfinite(v) for v in values) and min(values[:4]) > 0:
            result.append(dict(date=date, open=values[0], close=values[1], high=values[2],
                               low=values[3], volume=values[4], amount=values[5],
                               amplitude=values[6], pct_change=values[7], change=values[8],
                               turnover=values[9]))
    if not result:
        raise ValueError('数据源未返回有效日线')
    return sorted({r['date']: r for r in result}.values(), key=lambda r: r['date'])[-260:]


def fetch_sector_daily(code):
    start = (datetime.now() - timedelta(days=800)).strftime('%Y%m%d')
    response = DFCF.history(sector_symbol(code), start, '20500101', adjust=0)
    rows = response['raw']['data'].get('klines') or []
    result = []
    for row in rows:
        parts = row.split(',')
        if len(parts) < 11:
            continue
        values = [float(v) for v in parts[1:11]]
        if all(math.isfinite(v) for v in values) and min(values[:4]) > 0:
            result.append(dict(date=parts[0], open=values[0], close=values[1], high=values[2],
                               low=values[3], volume=values[4], amount=values[5],
                               amplitude=values[6], pct_change=values[7], change=values[8],
                               turnover=values[9]))
    if not result:
        raise ValueError('东方财富未返回有效板块日线')
    return sorted({r['date']: r for r in result}.values(), key=lambda r: r['date'])[-260:]


def register_details(app, connect, record_notice=None, history_refresh_allowed=None):
    def sector_history_refresh_allowed():
        if history_refresh_allowed is None:
            return True
        try:
            return bool(history_refresh_allowed())
        except Exception:
            return False

    def refreshed(source, action):
        try:
            result = action()
        except Exception as exc:
            if record_notice:
                record_notice(source, f'{type(exc).__name__}: {exc}')
            raise
        if record_notice and result.get('warnings'):
            record_notice(source, '；'.join(result['warnings']),
                          {'warnings': result['warnings'], 'code': result['code']})
        return result

    def initialize(conn):
        initialize_detail_cache(conn)
        conn.execute('''CREATE TABLE IF NOT EXISTS detail_quote_cache (
            code TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at TEXT NOT NULL, accessed_at TEXT NOT NULL)''')
        cutoff = (datetime.now() - timedelta(days=30)).isoformat()
        conn.execute("DELETE FROM detail_cache WHERE accessed_at<? AND ticker<>'sh000300' AND substr(ticker,3) NOT IN (SELECT item_code FROM watchlist WHERE item_type='stock')", (cutoff,))
        conn.execute("DELETE FROM detail_quote_cache WHERE accessed_at<? AND code NOT IN (SELECT item_code FROM watchlist WHERE item_type='stock')", (cutoff,))
        conn.commit()

    def read(code, update_history=False, update_quote=False):
        ticker = symbol(code)
        now = datetime.now().isoformat(timespec='seconds')
        warnings = []
        with connect() as conn:
            initialize(conn)
            if update_quote:
                try:
                    quote = fetch_quote(code)
                    conn.execute('INSERT OR REPLACE INTO detail_quote_cache VALUES (?,?,?,?)',
                                 (code, json.dumps(quote), now, now))
                except Exception:
                    warnings.append('东方财富当前行情更新失败，若有缓存则继续显示缓存')
            if update_history:
                for key in (ticker, 'sh000300'):
                    try:
                        rows = fetch_daily(key)
                        history_source = '东方财富'
                    except Exception:
                        warnings.append(
                            '东方财富' + ('个股' if key == ticker else '沪深300')
                            + '日线更新失败，若有缓存则继续显示缓存'
                        )
                        continue
                    try:
                        # Replace adjusted history as a whole to avoid mixing adjustment bases.
                        conn.execute('''INSERT OR REPLACE INTO detail_cache
                            (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)''',
                            (key, json.dumps(rows), now, now, history_source))
                    except Exception:
                        warnings.append(('个股' if key == ticker else '沪深300') + '日线更新失败，若有缓存则继续显示缓存')
            cached = conn.execute('SELECT * FROM detail_cache WHERE ticker=?', (ticker,)).fetchone()
            conn.execute('UPDATE detail_cache SET accessed_at=? WHERE ticker=?', (now, ticker))
            quote_cached = conn.execute('SELECT * FROM detail_quote_cache WHERE code=?', (code,)).fetchone()
            conn.execute('UPDATE detail_quote_cache SET accessed_at=? WHERE code=?', (now, code))
            benchmark = conn.execute('SELECT payload,source FROM detail_cache WHERE ticker=?', ('sh000300',)).fetchone()
            watched = conn.execute("SELECT added_at FROM watchlist WHERE item_type='stock' AND item_code=?", (code,)).fetchone()
            info = conn.execute('SELECT * FROM stock_daily WHERE code=? ORDER BY trade_date DESC LIMIT 1', (code,)).fetchone()
            cutoff = (datetime.now() - timedelta(days=400)).date().isoformat()
            rows = json.loads(cached['payload'])[-260:] if cached else []
            snapshot = {}
            if info:
                snapshot = {key: info[key] for key in ('trade_date','close','pct_change','amount','streak')}
                try:
                    snapshot.update(json.loads(info['payload'] or '{}'))
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            if quote_cached:
                snapshot.update(json.loads(quote_cached['payload']))
            history_for_streak = history_with_snapshot(
                rows, snapshot.get('trade_date'), snapshot.get('pct_change')
            )
            if history_for_streak:
                snapshot['streak'] = calculate_history_streak(history_for_streak)
            comparisons = []
            if benchmark:
                comparisons.append({'name': '沪深300', 'source': benchmark['source'],
                                    'rows': json.loads(benchmark['payload'])})
            # Only explicitly observed membership can select a board benchmark.
            boards = conn.execute('SELECT DISTINCT h.code,h.name,h.source FROM sector_history h JOIN sector_membership m ON m.sector_code=h.code WHERE m.stock_code=?', (code,)).fetchall()
            for board in boards:
                history = conn.execute('SELECT trade_date AS date, close FROM sector_history WHERE code=? AND source=? AND trade_date>=? AND close>0 ORDER BY trade_date', (board['code'], board['source'], cutoff)).fetchall()
                comparisons.append({'name': board['name'] + '（' + board['source'] + '）',
                                    'source': board['source'], 'rows': [dict(r) for r in history]})
            memberships = []
            for member in conn.execute('SELECT DISTINCT sector_code FROM sector_membership WHERE stock_code=? ORDER BY observed_at DESC', (code,)):
                board_code = member['sector_code']
                named = conn.execute("SELECT item_name FROM watchlist WHERE item_code=? AND item_type IN ('sector','industry','concept') LIMIT 1", (board_code,)).fetchone()
                if not named:
                    named = conn.execute('SELECT name AS item_name FROM sector_snapshot WHERE code=? ORDER BY collected_at DESC LIMIT 1', (board_code,)).fetchone()
                if not named:
                    named = conn.execute('SELECT name AS item_name FROM sector_history WHERE code=? ORDER BY trade_date DESC LIMIT 1', (board_code,)).fetchone()
                memberships.append({'code': board_code, 'name': named['item_name'] if named else board_code})
            conn.commit()
        return {'code': code, 'name': info['name'] if info else code, 'rows': rows,
                'cached': bool(cached), 'fetched_at': cached['fetched_at'] if cached else None,
                'source': (cached['source'] if cached else '东方财富') + ' · 个股前复权日线 · 成交量单位：手',
                'watch_date': watched['added_at'][:10] if watched else None,
                'snapshot': snapshot, 'memberships': memberships,
                'quote_fetched_at': quote_cached['fetched_at'] if quote_cached else None,
                'comparisons': comparisons, 'warnings': warnings}

    def read_sector(code, update_history=False):
        ticker = sector_symbol(code)
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        warnings = []
        with connect() as conn:
            initialize(conn)
            debug_cached_before = conn.execute(
                'SELECT fetched_at,source FROM detail_cache WHERE ticker=?', (ticker,)
            ).fetchone()
            watched = conn.execute(
                "SELECT item_name,item_type,added_at FROM watchlist WHERE item_type<>'stock' AND item_code=? ORDER BY added_at DESC LIMIT 1",
                (code,),
            ).fetchone()
            latest = conn.execute(
                'SELECT name,sector_type,collected_at,pct_change,amount FROM sector_snapshot WHERE code=? ORDER BY collected_at DESC LIMIT 1',
                (code,),
            ).fetchone()
            name = (watched['item_name'] if watched else None) or (latest['name'] if latest else None) or code
            kind = (latest['sector_type'] if latest else None) or (watched['item_type'] if watched and watched['item_type'] in ('industry','concept') else 'industry')
            if update_history:
                debug_primary_error = None
                try:
                    rows = fetch_sector_daily(code)
                    source = '东方财富'
                except Exception as exc:
                    debug_primary_error = f'{type(exc).__name__}: {exc}'
                    rows = None
                    warnings.append('东方财富板块日线更新失败，若有缓存则继续显示缓存')
                # #region debug-point E-G:sector-history-sources
                try:
                    urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7777/event', data=json.dumps({'sessionId':'board-streak-mismatch','runId':'post-fix-iteration-3','hypothesisId':'E','location':'details.py:read_sector:sources','msg':'[DEBUG] Eastmoney sector history attempted','data':{'code':code,'name':name,'kind':kind,'eastmoney_error':debug_primary_error,'rows_returned':len(rows) if rows else 0,'source':source if rows else None},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.2).read()
                except Exception:
                    pass
                # #endregion
                if rows:
                    conn.execute(
                        '''INSERT OR REPLACE INTO detail_cache
                           (ticker,payload,fetched_at,accessed_at,source) VALUES (?,?,?,?,?)''',
                        (ticker, json.dumps(rows), now, now, source),
                    )
            cached = conn.execute('SELECT * FROM detail_cache WHERE ticker=?', (ticker,)).fetchone()
            conn.execute('UPDATE detail_cache SET accessed_at=? WHERE ticker=?', (now, ticker))
            rows = json.loads(cached['payload'])[-260:] if cached else []
            snapshot = {'trade_date': latest['collected_at'][:10], 'pct_change': latest['pct_change'],
                        'amount': latest['amount']} if latest else {}
            for key in ('fund_flow_industry_1', 'fund_flow_concept_1'):
                metadata = conn.execute('SELECT value FROM app_metadata WHERE key=?', (key,)).fetchone()
                if not metadata:
                    continue
                match = next((item for item in json.loads(metadata[0]).get('items', []) if item.get('code') == code), None)
                if match:
                    snapshot.update({'close': match.get('close'), 'pct_change': match.get('pct_change'),
                                     'amount': match.get('amount'), 'net_flow': match.get('net_flow'),
                                     'trade_date': str(match.get('collected_at') or '')[:10]})
                    break
            quote_metadata = conn.execute(
                "SELECT value FROM app_metadata WHERE key='machine_board_quotes'"
            ).fetchone()
            if quote_metadata:
                quote_cache = json.loads(quote_metadata[0])
                quote = next(
                    (item for item in quote_cache.get('items', []) if item.get('code') == code),
                    None,
                )
                quote_date = str(
                    (quote or {}).get('quote_time') or quote_cache.get('fetched_at') or ''
                )[:10]
                if quote and quote_date >= str(snapshot.get('trade_date') or '')[:10]:
                    snapshot.update({
                        'close': quote.get('close'),
                        'pct_change': quote.get('pct_change'),
                        'trade_date': quote_date,
                        'quote_time': quote.get('quote_time') or quote_cache.get('fetched_at'),
                    })
            history = history_with_snapshot(rows, snapshot.get('trade_date'), snapshot.get('pct_change'))
            snapshot['streak'] = calculate_history_streak(history) if rows else None
            # #region debug-point A-B-D:detail-streak
            try:
                urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7777/event', data=json.dumps({'sessionId':'board-streak-mismatch','runId':'post-fix','hypothesisId':'A-B-D','location':'details.py:read_sector','msg':'[DEBUG] Sector detail streak prepared','data':{'code':code,'ticker':ticker,'update_history':update_history,'cache_before':bool(debug_cached_before),'cache_before_fetched_at':debug_cached_before['fetched_at'] if debug_cached_before else None,'cache_after':bool(cached),'cache_after_fetched_at':cached['fetched_at'] if cached else None,'cache_source':cached['source'] if cached else None,'rows':len(rows),'last_row_date':rows[-1].get('date') if rows else None,'snapshot_trade_date':snapshot.get('trade_date'),'snapshot_pct':snapshot.get('pct_change'),'response_streak':snapshot.get('streak')},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.2).read()
            except Exception:
                pass
            # #endregion
            benchmark = conn.execute('SELECT payload,source FROM detail_cache WHERE ticker=?', ('sh000300',)).fetchone()
            comparisons = [] if not benchmark else [{'name': '沪深300', 'source': benchmark['source'],
                                                       'rows': json.loads(benchmark['payload'])}]
            conn.commit()
        return {'kind': 'sector', 'sector_type': kind, 'code': code, 'name': name, 'rows': rows,
                'cached': bool(cached), 'fetched_at': cached['fetched_at'] if cached else None,
                'source': (cached['source'] if cached else '东方财富') + ' · 板块日线',
                'watch_date': watched['added_at'][:10] if watched else None,
                'snapshot': snapshot, 'memberships': [], 'quote_fetched_at': None,
                'comparisons': comparisons, 'warnings': warnings,
                'refresh_allowed': sector_history_refresh_allowed()}

    @app.get('/api/stocks/{code}/detail')
    def detail(code: str):
        return read(code)

    @app.post('/api/stocks/{code}/detail/refresh')
    def refresh_detail(code: str):
        return refreshed(f'个股日线 · {code}', lambda: read(code, update_history=True))

    @app.post('/api/stocks/{code}/detail/quote/refresh')
    def refresh_detail_quote(code: str):
        return refreshed(f'个股行情 · {code}', lambda: read(code, update_quote=True))

    @app.get('/api/sectors/{code}/detail')
    def sector_detail(code: str):
        return read_sector(code)

    @app.post('/api/sectors/{code}/detail/refresh')
    def refresh_sector_detail(code: str):
        return refreshed(f'板块日线 · {code}', lambda: read_sector(code, update_history=True))
