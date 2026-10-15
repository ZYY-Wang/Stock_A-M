from __future__ import annotations

import argparse
import asyncio
import base64
import calendar
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import urllib.request
from urllib.parse import parse_qs
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, time as clock_time
from pathlib import Path
from threading import Lock

import pandas as pd
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from .cli import run
from .refresh_state import RefreshState
from .refresh_notices import RefreshNotices
from .trading_calendar import TradingCalendar
from .core import Store, today_string
from .sectors import fetch_sector_constituents, fetch_sector_snapshot
from .dfcf_provider import fund_flow_sectors
from .details import (calculate_history_streak, history_with_snapshot,
                      refresh_watchlist_histories, refresh_watchlist_sector_histories)
from .notifications import (NotificationSettings, run_close_notification_check,
                            run_intraday_notification_check)
from .machine_selection import (MachineSelectionDataError, run_machine_selection,
                                refresh_machine_board_quotes, claim_machine_selection_attempt,
                                candidate_watchlist_keys, record_machine_selection_snapshot)


class WatchItem(BaseModel):
    item_type: str
    item_code: str
    item_name: str
    note: str = ""

class RefreshNoticeInput(BaseModel):
    source: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=20000)
    event_key: str = Field(min_length=1, max_length=100)
    created_at: datetime | None = None

AUTO_REFRESH_SECONDS = 600
MARKET_REFRESH_START = clock_time(9, 20)
MARKET_REFRESH_END = clock_time(15, 45)


def automatic_refresh_allowed(now, trading_calendar=None):
    in_window = now.weekday() < 5 and MARKET_REFRESH_START <= now.time() <= MARKET_REFRESH_END
    return in_window and (trading_calendar is None or trading_calendar.is_trading_day(now.date()))


def fresh_refresh_status(status, now, max_age_seconds=AUTO_REFRESH_SECONDS + 120):
    if status.get('running') or status.get('last_ok') is not True:
        return False
    try:
        finished = datetime.fromisoformat(status['last_finished_at'])
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=now.tzinfo)
        return 0 <= (now - finished).total_seconds() <= max_age_seconds
    except (KeyError, TypeError, ValueError):
        return False


def notification_refresh_ready(status, now, max_age_seconds=AUTO_REFRESH_SECONDS + 120):
    if status.get('running') or not status.get('last_notice_key'):
        return False
    results = {
        item.get('module'): item.get('ok')
        for item in status.get('last_results') or []
        if isinstance(item, dict)
    }
    if results:
        if not all(results.get(module) is True for module in ('stocks', 'indices')):
            return False
    elif status.get('last_ok') is not True:
        return False
    try:
        finished = datetime.fromisoformat(status['last_finished_at'])
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=now.tzinfo)
        return 0 <= (now - finished).total_seconds() <= max_age_seconds
    except (KeyError, TypeError, ValueError):
        return False


def add_calendar_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def create_app(root: Path | None = None, auto_refresh_seconds: float = AUTO_REFRESH_SECONDS) -> FastAPI:
    project_root = (root or Path.cwd()).resolve()
    db_path = project_root / "data" / "market.db"
    static_dir = Path(__file__).with_name("static")
    refresh_guard = Lock()
    shared_refresh = RefreshState(project_root / 'data')
    notices = RefreshNotices(project_root / 'data')
    trading_calendar = TradingCalendar(project_root / 'data')
    auto_allowed = lambda now: automatic_refresh_allowed(now, trading_calendar)
    prior_status = shared_refresh.read()
    if not prior_status.get('running') and (prior_status.get('last_ok') is False or prior_status.get('last_warnings')):
        notices.add('行情刷新', '；'.join(prior_status.get('last_warnings') or [])
                    or prior_status.get('last_error') or '刷新失败',
                    prior_status, event_key=prior_status.get('last_notice_key') or 'refresh:' + str(prior_status.get('last_started_at')),
                    created_at=prior_status.get('last_finished_at'))
    status_guard = Lock()
    watch_quote_guard = Lock()
    watch_quote_cache = {'codes': (), 'rows': [], 'retry_at': 0.0}

    def watched_board_quotes(codes):
        """Coalesce browser polls; failed requests also wait a minute before retry."""
        codes = tuple(sorted(set(codes)))
        if not auto_allowed(datetime.now().astimezone()):
            return []
        if not watch_quote_guard.acquire(blocking=False):
            return []
        try:
            if watch_quote_cache['codes'] != codes:
                watch_quote_cache.update(codes=codes, rows=[], retry_at=0.0)
            if time.monotonic() < watch_quote_cache['retry_at']:
                return watch_quote_cache['rows']
            from . import DFCF
            rows = []
            try:
                for offset in range(0, len(codes), 50):
                    response = DFCF.quotes(codes[offset:offset + 50])
                    rows.extend(response['raw']['data'].get('diff') or [])
                watch_quote_cache['rows'] = rows
            except Exception as exc:
                # Fall back to the normal persisted snapshot after a failed attempt.
                watch_quote_cache['rows'] = []
                notices.add('关注池板块行情', f'{type(exc).__name__}: {exc}；已保留旧缓存')
            finally:
                watch_quote_cache['retry_at'] = time.monotonic() + 60
            return watch_quote_cache['rows']
        finally:
            watch_quote_guard.release()
    refresh_status = {
        "enabled": auto_refresh_seconds > 0,
        "interval_seconds": auto_refresh_seconds,
        "running": False,
        "last_started_at": None,
        "last_finished_at": None,
        "last_ok": None,
        "last_warnings": [],
        "last_error": None,
        "last_results": [],
        "next_run_at": None,
    }

    def update_refresh_status(**values) -> None:
        with status_guard:
            refresh_status.update(values)

    def save_shared_refresh_status():
        with status_guard:
            shared_refresh.write({key: value for key, value in refresh_status.items()
                                  if key == 'running' or key.startswith('last_')})

    def perform_refresh():
        if not refresh_guard.acquire(blocking=False):
            return {"ok": False, "warnings": ["刷新正在进行"], "results": [], "skipped": True}
        try:
            acquired = shared_refresh.acquire()
        except Exception:
            refresh_guard.release()
            raise
        if not acquired:
            refresh_guard.release()
            return {"ok": False, "warnings": ["刷新正在进行"], "results": [], "skipped": True}
        try:
            update_refresh_status(**shared_refresh.read())
            started = datetime.now().astimezone()
            update_refresh_status(running=True, last_started_at=started.isoformat(timespec="seconds"),
                                  last_notice_key='refresh:' + secrets.token_hex(16),
                                  last_error=None, last_results=[], next_run_at=None)
            save_shared_refresh_status()
            from .refresh import refresh_spot
            result = refresh_spot(project_root)
            if result.get('ok'):
                history_warnings = refresh_watchlist_histories(db_path)
                history_warnings.extend(refresh_watchlist_sector_histories(db_path))
                machine_quotes = refresh_machine_board_quotes(db_path)
                history_warnings.extend(machine_quotes.get('warnings', []))
                if history_warnings:
                    result['warnings'] = [*result.get('warnings', []), *history_warnings]
            else:
                result['dependent_refresh_skipped'] = True
            update_refresh_status(last_ok=result.get("ok", False),
                                  last_warnings=result.get("warnings", []),
                                  last_results=result.get("results", []))
            if not result.get('ok') or result.get('warnings'):
                notices.add('行情刷新', '；'.join(result.get('warnings') or []) or '刷新失败',
                            result, event_key=refresh_status['last_notice_key'])
            return result
        except Exception as exc:
            update_refresh_status(last_ok=False, last_warnings=[], last_results=[],
                                  last_error=f"{type(exc).__name__}: {exc}"[:500])
            notices.add('行情刷新', f'{type(exc).__name__}: {exc}',
                        event_key=refresh_status.get('last_notice_key'))
            raise
        finally:
            finished = datetime.now().astimezone()
            next_run = finished + timedelta(seconds=auto_refresh_seconds)
            update_refresh_status(running=False,
                                  last_finished_at=finished.isoformat(timespec="seconds"),
                                  next_run_at=next_run.isoformat(timespec="seconds"))
            try:
                save_shared_refresh_status()
            finally:
                shared_refresh.release()
                refresh_guard.release()

    async def automatic_refresh_loop() -> None:
        while True:
            await asyncio.sleep(auto_refresh_seconds)
            if not auto_allowed(datetime.now().astimezone()):
                continue
            try:
                await asyncio.to_thread(perform_refresh)
            except Exception:
                # 状态接口已经记录错误；保留循环，下一周期继续重试。
                pass

    async def notification_loop(settings: NotificationSettings) -> None:
        while True:
            try:
                now = datetime.now().astimezone()
                status = shared_refresh.read()
                if notification_refresh_ready(status, now):
                    await asyncio.to_thread(
                        run_intraday_notification_check,
                        db_path, settings, now, status['last_notice_key'],
                    )
                await asyncio.to_thread(run_close_notification_check, db_path, settings, now)
            except Exception as exc:
                notices.add('飞书通知', f'{type(exc).__name__}: {exc}')
                update_refresh_status(last_warnings=[
                    *refresh_status.get("last_warnings", []),
                    f"飞书通知失败：{type(exc).__name__}: {exc}"[:500],
                ])
            await asyncio.sleep(60)

    async def machine_selection_loop() -> None:
        await asyncio.sleep(30)
        schedule = (clock_time(10, 30), clock_time(14, 0), clock_time(15, 30))
        while True:
            now = datetime.now().astimezone()
            if not auto_allowed(now):
                await asyncio.sleep(30)
                continue
            due = [value for value in schedule if now.time() >= value]
            if due:
                slot = due[-1]
                slot_key = f"{now.date().isoformat()}T{slot.strftime('%H:%M')}"
                with connect() as conn:
                    should_run = claim_machine_selection_attempt(conn, slot_key, now)
                if should_run:
                    try:
                        if not fresh_refresh_status(shared_refresh.read(), now):
                            raise MachineSelectionDataError(
                                '最近基础行情不可用，本次暂缓机选，等待下一轮10分钟行情刷新')
                        result = await asyncio.to_thread(run_machine_refresh, '自动机选')
                        await asyncio.to_thread(
                            record_machine_selection_snapshot,
                            db_path, now.date().isoformat(), slot.strftime('%H:%M'),
                            result.get('updated_at'),
                        )
                        with connect() as conn:
                            conn.executemany("INSERT OR REPLACE INTO app_metadata VALUES (?,?)", (
                                ('machine_selection_run_slot', slot_key),
                                ('machine_selection_run_date', now.date().isoformat()),
                            ))
                            conn.commit()
                    except Exception as exc:
                        if not isinstance(exc, HTTPException):
                            notices.add('自动机选', f'{type(exc).__name__}: {exc}')
                        update_refresh_status(last_warnings=[
                            *refresh_status.get('last_warnings', []),
                            f'机选关注失败：{type(exc).__name__}: {exc}'[:500],
                        ])
            await asyncio.sleep(30)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = None
        notification_task = None
        machine_task = None
        if auto_refresh_seconds > 0:
            next_run = datetime.now().astimezone() + timedelta(seconds=auto_refresh_seconds)
            update_refresh_status(next_run_at=next_run.isoformat(timespec="seconds"))
            task = asyncio.create_task(automatic_refresh_loop())
            machine_task = asyncio.create_task(machine_selection_loop())
        notification_settings = NotificationSettings.from_environment()
        if notification_settings is not None:
            notification_task = asyncio.create_task(notification_loop(notification_settings))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if notification_task is not None:
                notification_task.cancel()
                with suppress(asyncio.CancelledError):
                    await notification_task
            if machine_task is not None:
                machine_task.cancel()
                with suppress(asyncio.CancelledError):
                    await machine_task

    app = FastAPI(title="板块雷达", lifespan=lifespan)

    access_password = os.getenv("STOCK_MONITOR_ACCESS_PASSWORD", "")
    access_username = os.getenv("STOCK_MONITOR_ACCESS_USERNAME", "stock")
    session_cookie = "stock_monitor_session"
    expected_session = hmac.new(
        access_password.encode("utf-8"),
        f"stock-monitor:{access_username}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    def login_page(invalid: bool = False) -> HTMLResponse:
        error = '<p class="error">账号或密码不正确，请重新输入。</p>' if invalid else ""
        return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · 板块雷达</title><style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#07111f;color:#edf4ff;font:16px/1.5 system-ui,sans-serif}}
main{{width:min(92vw,400px);padding:32px;border:1px solid #263b57;border-radius:16px;background:#101d30;box-shadow:0 18px 60px #0008}}
h1{{margin:0 0 8px;font-size:28px}}p{{margin:0 0 22px;color:#9fb0c8}}label{{display:block;margin:14px 0 6px;color:#c9d6e8}}
input{{width:100%;padding:12px 14px;border:1px solid #344b6a;border-radius:9px;background:#081423;color:#fff;font-size:16px;outline:none}}input:focus{{border-color:#4e8cff}}
button{{width:100%;margin-top:22px;padding:12px;border:0;border-radius:9px;background:#4e8cff;color:#fff;font-size:17px;font-weight:700;cursor:pointer}}
.error{{margin:0 0 12px;color:#ff6b72}}
</style></head><body><main><h1>板块雷达</h1><p>登录后访问行情与关注数据</p>{error}
<form method="post" action="/login"><label for="username">账号</label><input id="username" name="username" autocomplete="username" required autofocus>
<label for="password">密码</label><input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">登录</button></form></main></body></html>""", status_code=401 if invalid else 200)

    @app.middleware("http")
    async def require_public_access_password(request, call_next):
        if not access_password:
            return await call_next(request)
        if request.url.path == "/login":
            if request.method == "GET":
                return login_page()
            if request.method == "POST":
                values = parse_qs((await request.body()).decode("utf-8", errors="replace"))
                username = values.get("username", [""])[0]
                password = values.get("password", [""])[0]
                if secrets.compare_digest(username, access_username) and secrets.compare_digest(password, access_password):
                    response = RedirectResponse("/", status_code=303)
                    response.set_cookie(
                        session_cookie,
                        expected_session,
                        max_age=30 * 24 * 60 * 60,
                        httponly=True,
                        secure=True,
                        samesite="lax",
                    )
                    return response
                return login_page(invalid=True)
            return Response(status_code=405)
        if request.url.path == "/logout":
            response = RedirectResponse("/login", status_code=303)
            response.delete_cookie(session_cookie)
            return response
        authorization = request.headers.get("Authorization", "")
        authenticated = secrets.compare_digest(request.cookies.get(session_cookie, ""), expected_session)
        if authorization.startswith("Basic "):
            try:
                decoded = base64.b64decode(authorization[6:], validate=True).decode("utf-8")
                username, password = decoded.split(":", 1)
                authenticated = (
                    secrets.compare_digest(username, access_username)
                    and secrets.compare_digest(password, access_password)
                )
            except (ValueError, UnicodeDecodeError):
                pass
        if not authenticated:
            if request.method == "GET" and (request.url.path == "/" or "text/html" in request.headers.get("accept", "")):
                return RedirectResponse("/login", status_code=303)
            return JSONResponse({"detail": "请先登录"}, status_code=401)
        return await call_next(request)

    def connect() -> sqlite3.Connection:
        store = Store(db_path)
        store.initialize()
        store.close()
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    @app.get("/")
    def index():
        return FileResponse(static_dir / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/app.css")
    def css():
        return FileResponse(static_dir / "app.css", media_type="text/css", headers={"Cache-Control": "no-store"})

    @app.get("/app.js")
    def js():
        return FileResponse(static_dir / "app.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @app.get('/detail.js')
    def detail_js():
        return FileResponse(static_dir / 'detail.js', media_type='text/javascript', headers={"Cache-Control": "no-store"})

    @app.get('/api/market-summary')
    def market_summary():
        with connect() as conn:
            row=conn.execute("SELECT value FROM app_metadata WHERE key='market_summary'").fetchone()
            if not row:
                return None
            data = json.loads(row[0])
            reference_date = str(data.get('reference_time') or '')[:10]
            previous = conn.execute(
                """SELECT trade_date, SUM(amount) AS amount
                   FROM stock_daily WHERE trade_date < ?
                   GROUP BY trade_date ORDER BY trade_date DESC LIMIT 1""",
                (reference_date,),
            ).fetchone()
            if previous and previous['amount'] is not None:
                data['yesterday_amount_yuan'] = float(previous['amount'])
                data['yesterday_trade_date'] = previous['trade_date']
            return data

    @app.get('/api/refresh-status')
    def get_refresh_status():
        with status_guard:
            status = {**refresh_status, **shared_refresh.read()}
        if status['running']:
            probe = RefreshState(project_root / 'data')
            if probe.acquire():
                # A worker terminated before publishing completion; its OS lock is gone.
                probe.release()
                status.update(running=False, last_ok=False,
                              last_error='上次刷新进程已结束，请重新刷新')
        return {**status, **notices.summary()}

    @app.get('/refresh-notices')
    def refresh_notices_page():
        return FileResponse(static_dir / 'refresh-notices.html', headers={'Cache-Control': 'no-store'})

    @app.get('/refresh-notices.js')
    def refresh_notices_js():
        return FileResponse(static_dir / 'refresh-notices.js', media_type='text/javascript',
                            headers={'Cache-Control': 'no-store'})

    @app.get('/notice-client.js')
    def notice_client_js():
        return FileResponse(static_dir / 'notice-client.js', media_type='text/javascript',
                            headers={'Cache-Control': 'no-store'})

    @app.get('/api/refresh-notices')
    def list_refresh_notices():
        return {'items': notices.list(), 'limit': 500}

    @app.post('/api/refresh-notices')
    def add_refresh_notice(value: RefreshNoticeInput):
        notices.add(value.source, value.message, event_key='browser:' + value.event_key,
                    created_at=value.created_at.isoformat(timespec='seconds') if value.created_at else None)
        return {'ok': True}

    @app.get("/api/overview")
    def overview():
        with connect() as conn:
            latest_stock = conn.execute("SELECT MAX(trade_date) d FROM stock_daily").fetchone()["d"]
            latest_sector = conn.execute("SELECT MAX(collected_at) d FROM sector_snapshot").fetchone()["d"]
            market = None
            if latest_stock:
                market = dict(conn.execute("""
                  SELECT COUNT(*) stocks,
                    SUM(CASE WHEN pct_change > 0 THEN 1 ELSE 0 END) up,
                    SUM(CASE WHEN pct_change < 0 THEN 1 ELSE 0 END) down,
                    SUM(CASE WHEN pct_change = 0 THEN 1 ELSE 0 END) flat,
                    SUM(amount) amount
                  FROM stock_daily WHERE trade_date = ?
                """, (latest_stock,)).fetchone())
            metadata = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_metadata")}
            sector_code = conn.execute(
                "SELECT code FROM sector_snapshot WHERE collected_at=? LIMIT 1", (latest_sector,)
            ).fetchone() if latest_sector else None
            sector_source = metadata.get("sectors_source") or ("东方财富" if sector_code and str(sector_code["code"]).startswith("BK") else None)
            return {"trade_date": latest_stock, "sector_time": latest_sector, "market": market,
                    "sources": {"stocks": metadata.get("stocks_source", "东方财富" if latest_stock else None),
                                "indices": metadata.get("indices_source", "东方财富" if latest_stock else None),
                                "sectors": metadata.get("sectors_source", sector_source)}}

    @app.get("/api/sectors")
    def sectors(period: int = 1, sector_type: str = "industry"):
        if period not in (1,5,10) or sector_type not in ('industry','concept'):
            raise HTTPException(422, detail='板块资金周期或类型无效')
        with connect() as conn:
            row=conn.execute("SELECT value FROM app_metadata WHERE key=?",
                             (f'fund_flow_{sector_type}_{period}',)).fetchone()
        if row:
            return json.loads(row[0])
        try:
            frame=fund_flow_sectors(sector_type,period)
        except Exception as exc:
            raise HTTPException(502,detail='东方财富板块资金流读取失败') from exc
        view=frame.astype(object).where(pd.notna(frame),None)
        return {'collected_at':frame['collected_at'].max(),'items':view.to_dict('records'),
                'period':period,'source':frame.attrs['source'],
                'source_url':frame.attrs['source_url'],'endpoint':frame.attrs['endpoint']}

    @app.get('/api/market-signals')
    def market_signals():
        with connect() as conn:
            index = conn.execute("SELECT * FROM index_daily WHERE code='000001' ORDER BY trade_date DESC LIMIT 1").fetchone()
            date = conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            counts = conn.execute('''SELECT COUNT(pct_change) total,
                SUM(CASE WHEN pct_change>0 THEN 1 ELSE 0 END) up,
                SUM(CASE WHEN pct_change<0 THEN 1 ELSE 0 END) down,
                SUM(CASE WHEN pct_change>=5 THEN 1 ELSE 0 END) strong,
                SUM(CASE WHEN pct_change<=-5 THEN 1 ELSE 0 END) weak
                FROM stock_daily WHERE trade_date=?''', (date,)).fetchone()
            alerts = []
            change = index['pct_change'] if index else None
            if change is not None and abs(change)>=1:
                alerts.append(f"上证指数{'上涨' if change>0 else '下跌'} {abs(change):.2f}%（阈值：±1%）")
            total = counts['total']
            if total:
                for field, label in [('up','上涨'),('down','下跌')]:
                    share = counts[field]/total
                    if share>=0.7:
                        alerts.append(f'{label}家数占比 {share:.1%}（阈值：70%，含平盘股票作为分母）')
                if index and index['trade_date']==date and change is not None and change>0 and counts['down']/total>=0.6:
                    alerts.append('指数与个股表现分化：上证上涨，但至少60%的个股下跌')
                for field,label in [('strong','涨幅≥5%'),('weak','跌幅≥5%')]:
                    if counts[field]/total>=0.1:
                        alerts.append(f"{label}的股票 {counts[field]} 只，占 {counts[field]/total:.1%}（阈值：10%）")
            return {'index': dict(index) if index else None, 'stock_date': date,
                    'alerts': alerts, 'available': bool(total or change is not None),
                    'note': '按本地最新快照检测，并非盘中实时预警。成交额暂不判定异动：未具备同一盘中时点或确认收盘的可比数据。'}

    @app.get('/api/stocks/search')
    def search_stocks(q: str = ''):
        q = q.strip()
        if len(q) > 80:
            raise HTTPException(422, detail='搜索关键词过长')
        with connect() as conn:
            date = conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            if not q or not date:
                return {'items': [], 'trade_date': date, 'total': 0}
            pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            where = "trade_date=? AND (code LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"
            params = (date, pattern, pattern)
            total = conn.execute('SELECT COUNT(*) FROM stock_daily WHERE ' + where, params).fetchone()[0]
            rows = conn.execute('SELECT code,name,close,pct_change FROM stock_daily WHERE ' + where +
                                ' ORDER BY CASE WHEN code=? THEN 0 WHEN name=? THEN 1 ELSE 2 END, code LIMIT 50',
                                (*params, q, q)).fetchall()
            return {'items': [dict(r) for r in rows], 'trade_date': date, 'total': total}

    @app.post("/api/refresh")
    def refresh():
        return perform_refresh()

    def legacy_refresh():
        errors = []
        try:
            run(project_root, today_string())
        except Exception as exc:
            errors.append(f"个股行情：{exc}")
        try:
            sectors = fetch_sector_snapshot()
            sector_source = sectors.attrs.get("source", "未知")
            store = Store(db_path)
            try:
                store.initialize()
                store.save_sectors(sectors)
                store.set_metadata("sectors_source", sector_source)
            finally:
                store.close()
        except Exception as exc:
            errors.append(f"板块行情：{exc}")
        if len(errors) == 2:
            raise HTTPException(502, detail="；".join(errors))
        return {"ok": True, "warnings": errors}

    def cached_sector_stocks(code: str, reason: str):
        with connect() as conn:
            trade_date = conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            rows = conn.execute(
                """SELECT s.code,s.name,s.close,s.pct_change,s.amount,s.payload,m.observed_at
                   FROM sector_membership m
                   JOIN stock_daily s ON s.code=m.stock_code AND s.trade_date=?
                   WHERE m.sector_code=?
                   ORDER BY s.pct_change DESC""",
                (trade_date, code),
            ).fetchall() if trade_date else []
        items = []
        for row in rows:
            item = dict(row)
            item.pop('observed_at', None)
            try:
                details = json.loads(item.pop('payload') or '{}')
            except (TypeError, ValueError, json.JSONDecodeError):
                details = {}
            item.update({key: details.get(key) for key in (
                'turnover', 'market_cap', 'float_market_cap', 'pe', 'pb'
            )})
            items.append(item)
        message = (f'{reason}；当前展示 {trade_date} 本地缓存'
                   if items else f'{reason}；暂无该板块成分股缓存')
        return {
            'items': items,
            'cached': True,
            'trade_date': trade_date,
            'source': '本地行情缓存',
            'message': message,
        }

    @app.get("/api/sectors/{code}/stocks")
    def sector_stocks(code: str):
        now = datetime.now().astimezone()
        try:
            frame = fetch_sector_constituents(code)
            cache_members(code, frame)
            cols = ["code", "name", "close", "pct_change", "amount", "turnover", "market_cap", "pe", "pb"]
            view = frame.reindex(columns=cols).astype(object)
            view = view.where(pd.notna(view), None)
            return {
                "items": view.to_dict("records"),
                "cached": False,
                "trade_date": now.date().isoformat(),
                "source": frame.attrs.get("source", "东方财富"),
            }
        except Exception as exc:
            cached = cached_sector_stocks(code, '东方财富成分股读取失败')
            if cached['items']:
                return cached
            raise HTTPException(502, detail=str(exc)) from exc

    @app.get("/api/watchlist")
    def watchlist(quotes: bool = False):
        with connect() as conn:
            rows = conn.execute("SELECT * FROM watchlist ORDER BY pinned DESC, added_at DESC").fetchall()
            items=[dict(x) for x in rows]
            watched_stocks = {x['item_code']: x for x in items if x['item_type'] == 'stock'}
            for item in watched_stocks.values():
                item['short_trend_rows'] = []
            if watched_stocks and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='detail_cache'"
            ).fetchone():
                for cached in conn.execute(
                    """SELECT c.ticker,c.payload FROM detail_cache c JOIN watchlist w
                       ON substr(c.ticker,3)=w.item_code
                       WHERE w.item_type='stock' AND substr(c.ticker,1,2) IN ('sh','sz','bj')"""
                ):
                    try:
                        history = json.loads(cached['payload'])
                        if isinstance(history, list):
                            # Same adjusted closes as the detail page; do not mix live quotes.
                            watched_stocks[cached['ticker'][2:]]['short_trend_rows'] = [
                                {'date': row.get('date'), 'close': row.get('close')}
                                if isinstance(row, dict) else {} for row in history[-6:]
                            ]
                    except (TypeError, ValueError):
                        pass
            links = conn.execute("""SELECT m.* FROM sector_membership m
                WHERE EXISTS (SELECT 1 FROM watchlist w WHERE w.item_type IN ('sector','industry','concept') AND w.item_code=m.sector_code)
                AND EXISTS (SELECT 1 FROM watchlist w WHERE w.item_type='stock' AND w.item_code=m.stock_code)
                """).fetchall()
            latest_stock=conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            market={}
            if latest_stock:
                for x in conn.execute('SELECT code,close,pct_change,streak FROM stock_daily WHERE trade_date=?',(latest_stock,)):
                    market[('stock',x['code'])]={'current_price':x['close'],'current_pct':x['pct_change'],
                                                 'streak':x['streak'],'quote_time':latest_stock,'quote_live':False}
                cache_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='detail_cache'"
                ).fetchone()
                if cache_table:
                    for cached in conn.execute("SELECT ticker,payload FROM detail_cache WHERE ticker<>'sh000300'"):
                        code = cached['ticker'][2:]
                        current = market.get(('stock', code))
                        if current is None:
                            continue
                        try:
                            history = history_with_snapshot(
                                json.loads(cached['payload']), latest_stock, current['current_pct']
                            )
                            current['streak'] = calculate_history_streak(history)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            pass
            for key in ('fund_flow_industry_1','fund_flow_concept_1'):
                row=conn.execute('SELECT value FROM app_metadata WHERE key=?',(key,)).fetchone()
                if row:
                    for x in json.loads(row[0]).get('items',[]):
                        market[('sector',x.get('code'))]={'current_price':x.get('close'),
                            'current_pct':x.get('pct_change'),'quote_time':x.get('collected_at'),
                            'quote_live':False}
            for x in conn.execute('SELECT code,pct_change,collected_at FROM sector_snapshot ORDER BY collected_at DESC'):
                market.setdefault(('sector',x['code']),{'current_price':None,'current_pct':x['pct_change'],
                                                        'quote_time':x['collected_at'],'quote_live':False})
            cache_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='detail_cache'"
            ).fetchone()
            if cache_table:
                for cached in conn.execute("SELECT ticker,payload FROM detail_cache WHERE ticker LIKE '90.BK%'"):
                    code = cached['ticker'][3:]
                    current = market.get(('sector', code))
                    if current is None:
                        continue
                    try:
                        history = history_with_snapshot(
                            json.loads(cached['payload']), str(current.get('quote_time') or '')[:10],
                            current.get('current_pct')
                        )
                        current['streak'] = calculate_history_streak(history)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        pass
        sector_items=[x for x in items if x['item_type']!='stock' and str(x['item_code']).startswith('BK')]
        if quotes and sector_items:
            try:
                for x in watched_board_quotes(['90.'+x['item_code'] for x in sector_items]):
                    stamp=datetime.fromtimestamp(x['f124']).astimezone().isoformat(timespec='seconds') if x.get('f124') else None
                    previous=market.get(('sector',x.get('f12')), {})
                    market[('sector',x.get('f12'))]={'current_price':x.get('f2'),'current_pct':x.get('f3'),
                                                      'streak':previous.get('streak'),
                                                      'quote_time':stamp,'quote_live':True}
            except Exception:
                pass
        for item in items:
            group='stock' if item['item_type']=='stock' else 'sector'
            item.update(market.get((group,item['item_code']),{'current_price':None,'current_pct':None,
                                                               'quote_time':None,'quote_live':False}))
        return {"items":items,"links":[dict(x) for x in links],"stock_trade_date":latest_stock}

    @app.get('/api/machine-watchlist')
    def machine_watchlist():
        """Machine-selected candidates. Selection rules will populate this table later."""
        with connect() as conn:
            items = [dict(row) for row in conn.execute(
                'SELECT * FROM machine_watchlist ORDER BY pinned DESC, selected_at DESC'
            )]
            latest_stock = conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            metadata = {}
            for key in ('fund_flow_industry_1', 'fund_flow_concept_1'):
                row = conn.execute('SELECT value FROM app_metadata WHERE key=?', (key,)).fetchone()
                if row:
                    for value in json.loads(row[0]).get('items', []):
                        metadata[value.get('code')] = value
            quote_row = conn.execute(
                "SELECT value FROM app_metadata WHERE key='machine_board_quotes'"
            ).fetchone()
            if quote_row:
                quote_cache = json.loads(quote_row[0])
                for value in quote_cache.get('items', []):
                    metadata[value.get('code')] = {
                        **value, 'collected_at': value.get('quote_time') or quote_cache.get('fetched_at')
                    }
            for item in items:
                if item['item_type'] == 'stock' and latest_stock:
                    current = conn.execute(
                        'SELECT close,pct_change FROM stock_daily WHERE trade_date=? AND code=?',
                        (latest_stock, item['item_code']),
                    ).fetchone()
                    item.update(current_price=current['close'] if current else None,
                                current_pct=current['pct_change'] if current else None,
                                quote_time=latest_stock)
                    ticker = ('sh' if item['item_code'].startswith('6') else
                              'bj' if item['item_code'].startswith(('4','8','92')) else 'sz') + item['item_code']
                else:
                    current = metadata.get(item['item_code'])
                    if current:
                        item.update(current_price=current.get('close'), current_pct=current.get('pct_change'),
                                    quote_time=current.get('collected_at'))
                    else:
                        snapshot = conn.execute(
                            'SELECT pct_change,collected_at FROM sector_snapshot WHERE code=? ORDER BY collected_at DESC LIMIT 1',
                            (item['item_code'],),
                        ).fetchone()
                        item.update(current_price=None,
                                    current_pct=snapshot['pct_change'] if snapshot else None,
                                    quote_time=snapshot['collected_at'] if snapshot else None)
                    ticker = '90.' + item['item_code']
                cached = conn.execute(
                    "SELECT payload,fetched_at,source FROM detail_cache WHERE ticker=?", (ticker,)
                ).fetchone() if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='detail_cache'"
                ).fetchone() else None
                try:
                    selected_payload = json.loads(item.get('payload') or '{}')
                except (TypeError, ValueError, json.JSONDecodeError):
                    selected_payload = {}
                item['streak'] = selected_payload.get('streak')
                item['streak_date'] = selected_payload.get('history_date')
                item['streak_source'] = selected_payload.get('history_source')
                authoritative_board_streak = (
                    item['item_type'] != 'stock' and 'streak' in selected_payload
                )
                debug_streak_error = None
                if cached and not authoritative_board_streak:
                    try:
                        history = history_with_snapshot(json.loads(cached['payload']),
                                                        str(item.get('quote_time') or '')[:10],
                                                        item.get('current_pct'))
                        item['streak'] = calculate_history_streak(history)
                        item['streak_date'] = history[-1].get('date') if history else None
                        item['streak_source'] = cached['source']
                    except (TypeError, ValueError, json.JSONDecodeError) as exc:
                        debug_streak_error = f'{type(exc).__name__}: {exc}'
                        pass
                # #region debug-point A-C:list-streak
                try:
                    urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7777/event', data=json.dumps({'sessionId':'board-streak-mismatch','runId':'post-fix','hypothesisId':'A-C','location':'web.py:machine_watchlist','msg':'[DEBUG] Machine list streak prepared','data':{'code':item['item_code'],'item_type':item['item_type'],'ticker':ticker,'cache_present':bool(cached),'cache_fetched_at':cached['fetched_at'] if cached else None,'cache_source':cached['source'] if cached else None,'quote_time':item.get('quote_time'),'current_pct':item.get('current_pct'),'selected_payload_streak':selected_payload.get('streak'),'response_streak':item.get('streak'),'error':debug_streak_error},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.2).read()
                except Exception:
                    pass
                # #endregion
            status = {row['key']: row['value'] for row in conn.execute(
                "SELECT key,value FROM app_metadata WHERE key LIKE 'machine_selection_%'"
            )}
        links = []
        machine_boards = {item['item_code'] for item in items if item['item_type'] != 'stock'}
        for item in items:
            if item['item_type'] != 'stock':
                continue
            try:
                payload = json.loads(item.get('payload') or '{}')
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            for board in payload.get('boards', []):
                if board.get('code') in machine_boards:
                    links.append({'sector_code': board['code'], 'stock_code': item['item_code']})
        summary = json.loads(status.get('machine_selection_summary', '{}'))
        return {'items': items, 'links': links, 'stock_trade_date': latest_stock, 'rules_configured': True,
                'updated_at': status.get('machine_selection_updated_at'),
                'summary': summary}

    @app.get('/api/candidate-watchlist')
    def candidate_watchlist():
        """Current machine pool items present in all six recent scheduled snapshots."""
        data = machine_watchlist()
        with connect() as conn:
            eligible, qualification = candidate_watchlist_keys(conn)
        items = [
            item for item in data['items']
            if (item['item_type'], item['item_code']) in eligible
        ]
        keys = {(item['item_type'], item['item_code']) for item in items}
        board_codes = {code for item_type, code in keys if item_type != 'stock'}
        stock_codes = {code for item_type, code in keys if item_type == 'stock'}
        links = [
            link for link in data.get('links', [])
            if link['sector_code'] in board_codes and link['stock_code'] in stock_codes
        ]
        return {
            **data,
            'items': items,
            'links': links,
            'updated_at': qualification.get('latest_completed_at'),
            'summary': {
                'boards': len(board_codes),
                'stocks': len(stock_codes),
            },
            'qualification': qualification,
        }

    @app.post('/api/machine-watchlist/refresh')
    def refresh_machine_watchlist():
        now = datetime.now().astimezone()
        # #region debug-point A:manual-route
        try:
            urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7778/event', data=json.dumps({'sessionId':'holiday-cached-selection','runId':'post-fix','hypothesisId':'A','location':'web.py:refresh_machine_watchlist','msg':'[DEBUG] Manual machine route branch','data':{'now':now.isoformat(timespec='seconds'),'trading_day':trading_calendar.is_trading_day(now.date()),'branch':'live-manual'},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.3).read()
        except Exception:
            pass
        # #endregion
        # #region debug-point B-D:flow-cache
        try:
            with connect() as debug_conn:
                debug_flows = {}
                for debug_kind, debug_period in (('industry', 1), ('industry', 5), ('concept', 1), ('concept', 5)):
                    debug_key = f'fund_flow_{debug_kind}_{debug_period}'
                    debug_row = debug_conn.execute('SELECT value FROM app_metadata WHERE key=?', (debug_key,)).fetchone()
                    debug_payload = json.loads(debug_row['value']) if debug_row else {}
                    debug_items = debug_payload.get('items', []) if isinstance(debug_payload, dict) else []
                    debug_incoming = [item for item in debug_items if isinstance(item, dict) and item.get('flow_direction') == 'in']
                    debug_flows[debug_key] = {'items':len(debug_items),'incoming':len(debug_incoming),'max_inflow_rank':max((item.get('flow_rank') or 0 for item in debug_incoming),default=0),'collected_at':debug_payload.get('collected_at') if isinstance(debug_payload,dict) else None}
                debug_snapshot = debug_conn.execute("SELECT value FROM app_metadata WHERE key='machine_selection_replay_snapshot'").fetchone()
                debug_latest = debug_conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
            urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7778/event', data=json.dumps({'sessionId':'holiday-cached-selection','runId':'post-fix','hypothesisId':'B-D','location':'web.py:refresh_machine_watchlist','msg':'[DEBUG] Cached flow inputs inventoried','data':{'latest_stock_date':debug_latest,'flows':debug_flows,'replay_snapshot_present':bool(debug_snapshot)},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.3).read()
        except Exception:
            pass
        # #endregion
        # #region debug-point C-E:selection-cache
        try:
            with connect() as debug_conn:
                debug_machine_rows = debug_conn.execute('SELECT item_type,payload FROM machine_watchlist').fetchall()
                debug_payload_keys = set()
                for debug_row in debug_machine_rows:
                    try:
                        debug_value = json.loads(debug_row['payload'] or '{}')
                        if isinstance(debug_value, dict):
                            debug_payload_keys.update(debug_value)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        pass
                debug_memberships = debug_conn.execute('SELECT COUNT(*),COUNT(DISTINCT sector_code) FROM sector_membership').fetchone()
                debug_detail_rows = debug_conn.execute("SELECT payload FROM detail_cache WHERE substr(ticker,1,2) IN ('sh','sz','bj')").fetchall() if debug_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='detail_cache'").fetchone() else []
                debug_latest = debug_conn.execute('SELECT MAX(trade_date) FROM stock_daily').fetchone()[0]
                debug_matching_histories = 0
                for debug_row in debug_detail_rows:
                    try:
                        debug_history = json.loads(debug_row['payload'])
                        debug_matching_histories += int(isinstance(debug_history, list) and bool(debug_history) and debug_history[-1].get('date') == debug_latest)
                    except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
                        pass
            urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:7778/event', data=json.dumps({'sessionId':'holiday-cached-selection','runId':'post-fix','hypothesisId':'C-E','location':'web.py:refresh_machine_watchlist','msg':'[DEBUG] Selection replay caches inventoried','data':{'machine_rows':len(debug_machine_rows),'machine_payload_keys':sorted(debug_payload_keys),'membership_rows':debug_memberships[0],'membership_boards':debug_memberships[1],'stock_history_caches':len(debug_detail_rows),'histories_at_latest_date':debug_matching_histories,'latest_stock_date':debug_latest},'ts':int(time.time()*1000)}).encode(), headers={'Content-Type':'application/json'}), timeout=.3).read()
        except Exception:
            pass
        # #endregion
        return run_machine_refresh('手动机选')

    def run_machine_refresh(source, use_cached=False):
        try:
            result = (run_machine_selection(db_path, use_cached=True)
                      if use_cached else run_machine_selection(db_path))
            quotes = ({'boards': 0, 'warnings': []}
                      if use_cached else refresh_machine_board_quotes(db_path))
        except MachineSelectionDataError as exc:
            notices.add(source, str(exc))
            raise HTTPException(503, detail=str(exc)) from exc
        except ValueError as exc:
            notices.add(source, str(exc) + '；已保留上次机选结果')
            raise HTTPException(422, detail=str(exc) + '；已保留上次机选结果') from exc
        except Exception as exc:
            notices.add(source, f'{type(exc).__name__}: {exc}')
            raise
        result['quote_boards'] = quotes.get('boards', 0)
        result['warnings'] = [*result.get('warnings', []), *quotes.get('warnings', [])]
        if result['warnings']:
            notices.add(source, '；'.join(result['warnings']), result)
        return result

    @app.post('/api/machine-watchlist/{item_type}/{item_code}/pin')
    def pin_machine_watch(item_type: str, item_code: str, pinned: bool = True):
        with connect() as conn:
            result = conn.execute(
                'UPDATE machine_watchlist SET pinned=? WHERE item_type=? AND item_code=?',
                (int(pinned), item_type, item_code),
            )
            if not result.rowcount:
                raise HTTPException(404, detail='机选记录不存在')
            conn.commit()
        return {'ok': True, 'pinned': pinned}

    def cache_members(code, frame):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        members = []
        for value in frame.get('code', []):
            text = str(value).removesuffix('.0')
            for prefix in ('sh', 'sz', 'bj'):
                text = text.removeprefix(prefix)
            if text.isdigit() and len(text) <= 6:
                members.append((code, text.zfill(6), now))
        with connect() as conn:
            conn.executemany('INSERT OR REPLACE INTO sector_membership VALUES (?, ?, ?)', members)
            conn.commit()

    @app.post('/api/watchlist/refresh-links')
    def refresh_watch_links():
        with connect() as conn:
            boards = conn.execute("SELECT DISTINCT item_code FROM watchlist WHERE item_type IN ('sector','industry','concept')").fetchall()
        warnings = []
        for board in boards:
            code = board['item_code']
            try:
                frame = fetch_sector_constituents(code)
                if frame.empty:
                    raise ValueError('未返回成分股')
                cache_members(code, frame)
            except Exception:
                warnings.append(f'{code} 关联读取失败，保留已有记录')
        if warnings:
            notices.add('更新关注关联', '；'.join(warnings), {'warnings': warnings})
        return {'warnings': warnings}

    @app.post("/api/watchlist")
    def add_watch(item: WatchItem):
        now = datetime.now().astimezone()
        expires = add_calendar_months(now, 3)
        with connect() as conn:
            conn.execute("""INSERT INTO watchlist
                (item_type,item_code,item_name,added_at,expires_at,note) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_type,item_code) DO UPDATE SET item_name=excluded.item_name,
                added_at=excluded.added_at, expires_at=excluded.expires_at, note=excluded.note""", (
                item.item_type, item.item_code, item.item_name, now.isoformat(timespec="seconds"),
                expires.isoformat(timespec="seconds"), item.note,
            ))
            conn.commit()
        return {"ok": True}

    @app.post("/api/watchlist/{item_type}/{item_code}/extend")
    def extend_watch(item_type: str, item_code: str, period: str):
        if period not in ("15d", "1m"):
            raise HTTPException(422, detail="延期选项无效")
        now = datetime.now().astimezone()
        with connect() as conn:
            row = conn.execute(
                "SELECT expires_at FROM watchlist WHERE item_type=? AND item_code=?",
                (item_type, item_code),
            ).fetchone()
            if not row:
                raise HTTPException(404, detail="关注记录不存在")
            try:
                current = datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else now
            except ValueError:
                current = now
            if current.tzinfo is None:
                current = current.replace(tzinfo=now.tzinfo)
            base = max(current, now)
            expires = base + timedelta(days=15) if period == "15d" else add_calendar_months(base, 1)
            value = expires.isoformat(timespec="seconds")
            conn.execute(
                "UPDATE watchlist SET expires_at=? WHERE item_type=? AND item_code=?",
                (value, item_type, item_code),
            )
            conn.commit()
        return {"ok": True, "expires_at": value}

    @app.post("/api/watchlist/{item_type}/{item_code}/pin")
    def pin_watch(item_type: str, item_code: str, pinned: bool = True):
        with connect() as conn:
            result = conn.execute(
                "UPDATE watchlist SET pinned=? WHERE item_type=? AND item_code=?",
                (int(pinned), item_type, item_code),
            )
            if not result.rowcount:
                raise HTTPException(404, detail="关注记录不存在")
            conn.commit()
        return {"ok": True, "pinned": pinned}

    @app.delete("/api/watchlist/{item_type}/{item_code}")
    def remove_watch(item_type: str, item_code: str):
        with connect() as conn:
            conn.execute("DELETE FROM watchlist WHERE item_type=? AND item_code=?", (item_type, item_code))
            conn.commit()
        return {"ok": True}

    from .details import register_details
    register_details(
        app, connect, record_notice=notices.add,
    )
    from .activity import register_activity
    register_activity(app, connect, record_notice=notices.add)
    from .dfcf_diagnostics import register_dfcf_diagnostics
    register_dfcf_diagnostics(app, connect, static_dir)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="启动板块雷达仪表盘")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--auto-refresh-seconds", type=float, default=AUTO_REFRESH_SECONDS)
    args = parser.parse_args()
    uvicorn.run(create_app(args.root, auto_refresh_seconds=args.auto_refresh_seconds),
                host=args.host, port=args.port)


if __name__ == "__main__":
    main()
