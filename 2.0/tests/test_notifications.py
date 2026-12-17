import json
import sqlite3
from datetime import datetime

import pytest

from stock_monitor.notifications import (NotificationSettings, run_close_notification_check,
                                         run_intraday_notification_check,
                                         run_notification_check)


def seed_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
      CREATE TABLE app_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE stock_daily(trade_date TEXT, code TEXT, name TEXT, close REAL, pct_change REAL, amount REAL, streak INTEGER, direction INTEGER, payload TEXT);
      CREATE TABLE index_daily(trade_date TEXT, code TEXT, name TEXT, close REAL, pct_change REAL, amount REAL);
      CREATE TABLE watchlist(item_type TEXT, item_code TEXT, item_name TEXT, added_at TEXT, expires_at TEXT, note TEXT, pinned INTEGER);
      CREATE TABLE machine_watchlist(item_type TEXT, item_code TEXT, item_name TEXT, selected_at TEXT, reason TEXT, score REAL, payload TEXT, pinned INTEGER);
    """)
    rows = [('2026-09-14', f'{i:06}', '测试', 10, -4 if i < 8 else 1, 100_000_000, -1, -1, None) for i in range(10)]
    conn.executemany('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?,?)', rows)
    conn.execute("INSERT INTO index_daily VALUES ('2026-09-14','000001','上证指数',3894.28,1.2,100)")
    conn.execute("INSERT INTO watchlist VALUES ('stock','000001','关注测试','2026-09-01',NULL,'',0)")
    conn.commit()
    conn.close()


def test_alert_dedup_and_close_summary(tmp_path, monkeypatch):
    db = tmp_path / 'market.db'
    seed_db(db)
    messages = []
    monkeypatch.setattr('stock_monitor.notifications.send_message', lambda settings, body, key: messages.append((body, key)) or key)
    settings = NotificationSettings('cli', 'profile', 'chat', 'https://example.test')

    run_notification_check(db, settings, datetime(2026, 9, 14, 10, 0), 'refresh-1')
    run_notification_check(db, settings, datetime(2026, 9, 14, 10, 5), 'refresh-2')
    assert len(messages) == 1
    assert '盘中提醒' in messages[0][0]
    assert '上证指数上涨' in messages[0][0]
    assert '下跌家数占比' in messages[0][0]
    assert '关注测试' not in messages[0][0]

    run_notification_check(db, settings, datetime(2026, 9, 14, 15, 10))
    run_notification_check(db, settings, datetime(2026, 9, 14, 16, 0))
    assert len(messages) == 2
    assert '收盘汇总' in messages[1][0]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT value FROM app_metadata WHERE key='notification_close_date'").fetchone()[0] == '2026-09-14'


def test_machine_stocks_alert_on_rise_drop_and_trend_failure_once_per_refresh(tmp_path, monkeypatch):
    db = tmp_path / 'market.db'
    seed_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE stock_daily SET pct_change=0")
        conn.executemany("UPDATE stock_daily SET pct_change=? WHERE code=?", [
            (1.0, '000001'), (5.0, '000002'), (1.0, '000003'),
        ])
        conn.execute("UPDATE index_daily SET pct_change=0")
        conn.executemany("INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)", [
            ('stock', '000001', '急涨样本', '2026-09-14T09:30:00+08:00', '', 1, '{}', 0),
            ('stock', '000002', '急跌样本', '2026-09-14T09:30:00+08:00', '', 1, '{}', 0),
            ('stock', '000003', '失效样本', '2026-09-14T09:30:00+08:00', '', 1, '{}', 0),
        ])
        conn.commit()

    messages = []
    monkeypatch.setattr('stock_monitor.notifications.send_message',
                        lambda settings, body, key: messages.append((body, key)) or key)
    settings = NotificationSettings('cli', 'profile', 'chat')
    assert run_intraday_notification_check(
        db, settings, datetime(2026, 9, 14, 10, 0), 'refresh-1'
    ) == []

    with sqlite3.connect(db) as conn:
        conn.executemany("UPDATE stock_daily SET pct_change=? WHERE code=?", [
            (4.2, '000001'), (2.5, '000002'), (-0.2, '000003'),
        ])
        conn.commit()
    run_intraday_notification_check(db, settings, datetime(2026, 9, 14, 10, 10), 'refresh-2')
    run_intraday_notification_check(db, settings, datetime(2026, 9, 14, 10, 11), 'refresh-2')

    assert len(messages) == 1
    body = messages[0][0]
    assert '急涨样本' in body and '急涨 +3.20 个百分点' in body
    assert '急跌样本' in body and '急跌 -2.50 个百分点' in body
    assert '失效样本' in body and '趋势失效' in body


def test_failed_intraday_send_does_not_advance_machine_snapshot(tmp_path, monkeypatch):
    db = tmp_path / 'market.db'
    seed_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE stock_daily SET pct_change=0")
        conn.execute("UPDATE stock_daily SET pct_change=1 WHERE code='000001'")
        conn.execute("UPDATE index_daily SET pct_change=0")
        conn.execute("INSERT INTO machine_watchlist VALUES (?,?,?,?,?,?,?,?)",
                     ('stock', '000001', '重试样本', '2026-09-14', '', 1, '{}', 0))
        conn.commit()
    settings = NotificationSettings('cli', 'profile', 'chat')
    run_intraday_notification_check(db, settings, datetime(2026, 9, 14, 10, 0), 'refresh-1')
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE stock_daily SET pct_change=4.5 WHERE code='000001'")
        conn.commit()

    monkeypatch.setattr('stock_monitor.notifications.send_message',
                        lambda *args: (_ for _ in ()).throw(RuntimeError('offline')))
    with pytest.raises(RuntimeError, match='offline'):
        run_intraday_notification_check(db, settings, datetime(2026, 9, 14, 10, 10), 'refresh-2')

    sent = []
    monkeypatch.setattr('stock_monitor.notifications.send_message',
                        lambda settings, body, key: sent.append(body) or key)
    run_intraday_notification_check(db, settings, datetime(2026, 9, 14, 10, 11), 'refresh-2')
    assert len(sent) == 1
    assert '重试样本' in sent[0]


def test_close_summary_remains_independent_from_intraday_refresh(tmp_path, monkeypatch):
    db = tmp_path / 'market.db'
    seed_db(db)
    sent = []
    monkeypatch.setattr('stock_monitor.notifications.send_message',
                        lambda settings, body, key: sent.append(body) or key)
    settings = NotificationSettings('cli', 'profile', 'chat')
    assert run_close_notification_check(db, settings, datetime(2026, 9, 14, 15, 9)) == []
    run_close_notification_check(db, settings, datetime(2026, 9, 14, 15, 10))
    run_close_notification_check(db, settings, datetime(2026, 9, 14, 15, 20))
    assert len(sent) == 1
    assert '收盘汇总' in sent[0]
