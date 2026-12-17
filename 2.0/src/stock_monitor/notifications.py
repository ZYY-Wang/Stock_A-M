from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path


MACHINE_RISE_POINTS = 3.0
MACHINE_DROP_POINTS = 2.0


@dataclass(frozen=True)
class NotificationSettings:
    cli: str
    profile: str
    chat_id: str
    public_url: str = ""

    @classmethod
    def from_environment(cls) -> "NotificationSettings | None":
        cli = os.getenv("STOCK_MONITOR_LARK_CLI", "").strip()
        profile = os.getenv("STOCK_MONITOR_LARK_PROFILE", "").strip()
        chat_id = os.getenv("STOCK_MONITOR_LARK_CHAT_ID", "").strip()
        if not all((cli, profile, chat_id)):
            return None
        return cls(cli, profile, chat_id, os.getenv("STOCK_MONITOR_PUBLIC_URL", "").strip())


def _money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value / 100_000_000:.2f}亿"


def _link(settings: NotificationSettings) -> str:
    return f"\n\n[打开板块雷达]({settings.public_url})" if settings.public_url else ""


def send_message(settings: NotificationSettings, markdown: str, idempotency_key: str) -> str:
    result = subprocess.run(
        [
            settings.cli, "--profile", settings.profile, "im", "+messages-send",
            "--chat-id", settings.chat_id, "--markdown", markdown, "--as", "bot",
            "--idempotency-key", idempotency_key[:50],
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "飞书消息发送失败").strip()[:500])
    payload = json.loads(result.stdout)
    if not payload.get("ok"):
        raise RuntimeError(str(payload.get("error") or "飞书消息发送失败")[:500])
    return payload["data"]["message_id"]


def _market_snapshot(conn: sqlite3.Connection, trade_date: str) -> dict:
    conn.row_factory = sqlite3.Row
    counts = conn.execute(
        """SELECT COUNT(*) total,
        SUM(CASE WHEN pct_change>0 THEN 1 ELSE 0 END) up,
        SUM(CASE WHEN pct_change<0 THEN 1 ELSE 0 END) down,
        SUM(CASE WHEN pct_change=0 THEN 1 ELSE 0 END) flat,
        SUM(CASE WHEN pct_change>=5 THEN 1 ELSE 0 END) strong,
        SUM(CASE WHEN pct_change<=-5 THEN 1 ELSE 0 END) weak,
        SUM(CASE WHEN pct_change>=9.8 THEN 1 ELSE 0 END) limit_up,
        SUM(CASE WHEN pct_change<=-9.8 THEN 1 ELSE 0 END) limit_down,
        SUM(amount) amount
        FROM stock_daily WHERE trade_date=?""",
        (trade_date,),
    ).fetchone()
    index = conn.execute(
        "SELECT close,pct_change FROM index_daily WHERE trade_date=? AND code='000001'",
        (trade_date,),
    ).fetchone()
    return {"counts": dict(counts), "index": dict(index) if index else None}


def _active_market_alerts(conn: sqlite3.Connection, trade_date: str) -> list[dict[str, str]]:
    snapshot = _market_snapshot(conn, trade_date)
    counts, index = snapshot["counts"], snapshot["index"]
    total = counts["total"] or 0
    alerts: list[dict[str, str]] = []
    if index and index["pct_change"] is not None and abs(index["pct_change"]) >= 1:
        direction = "上涨" if index["pct_change"] > 0 else "下跌"
        alerts.append({"key": f"index:{direction}", "text": f"上证指数{direction} {abs(index['pct_change']):.2f}%"})
    if total:
        for field, label in (("up", "上涨"), ("down", "下跌")):
            share = (counts[field] or 0) / total
            if share >= 0.7:
                alerts.append({"key": f"breadth:{field}", "text": f"{label}家数占比 {share:.1%}"})
    return alerts


def _machine_stock_snapshot(conn: sqlite3.Connection, trade_date: str) -> dict[str, dict]:
    rows = conn.execute(
        """SELECT m.item_code,m.item_name,s.pct_change
        FROM machine_watchlist m
        JOIN stock_daily s ON s.code=m.item_code AND s.trade_date=?
        WHERE m.item_type='stock' AND s.pct_change IS NOT NULL""",
        (trade_date,),
    ).fetchall()
    return {
        row["item_code"]: {
            "name": row["item_name"],
            "pct_change": float(row["pct_change"]),
        }
        for row in rows
    }


def _machine_stock_alerts(previous: dict[str, dict], current: dict[str, dict]) -> list[dict[str, str]]:
    alerts = []
    for code, item in current.items():
        prior = previous.get(code)
        if not prior or prior.get("pct_change") is None:
            continue
        before, after = float(prior["pct_change"]), item["pct_change"]
        delta = after - before
        signals, keys = [], []
        if delta >= MACHINE_RISE_POINTS:
            signals.append(f"较上次行情更新急涨 {delta:+.2f} 个百分点（{before:+.2f}% → {after:+.2f}%）")
            keys.append("rise")
        if delta <= -MACHINE_DROP_POINTS:
            signals.append(f"较上次行情更新急跌 {delta:+.2f} 个百分点（{before:+.2f}% → {after:+.2f}%）")
            keys.append("drop")
        if before > 0 >= after:
            signals.append("趋势失效：由上涨转为非上涨")
            keys.append("trend-failed")
        if signals:
            alerts.append({
                "key": f"machine:{code}:{','.join(keys)}",
                "text": f"机选股 {item['name']}（{code}）：{'；'.join(signals)}",
            })
    return alerts


def _metadata(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _set_metadata(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO app_metadata(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def _json_metadata(conn: sqlite3.Connection, key: str, default):
    try:
        return json.loads(_metadata(conn, key) or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def run_intraday_notification_check(
    db_path: Path,
    settings: NotificationSettings,
    now: datetime | None = None,
    refresh_key: str | None = None,
) -> list[str]:
    now = now or datetime.now().astimezone()
    today = now.date().isoformat()
    if now.weekday() >= 5 or not db_path.exists():
        return []
    in_session = time(9, 30) <= now.time() <= time(11, 30) or time(13, 0) <= now.time() <= time(15, 0)
    if not in_session:
        return []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        latest_row = conn.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()
        if not latest_row or latest_row[0] != today:
            return []
        if refresh_key and _metadata(conn, "notification_last_refresh_key") == refresh_key:
            return []

        market_alerts = _active_market_alerts(conn, today)
        market_state_key = f"notification_market_alert_keys:{today}"
        previous_market = set(_json_metadata(conn, market_state_key, []))
        fresh_market = [item for item in market_alerts if item["key"] not in previous_market]

        machine_state_key = f"notification_machine_snapshot:{today}"
        previous_payload = _json_metadata(conn, machine_state_key, {})
        if not isinstance(previous_payload, dict):
            previous_payload = {}
        previous_machine = previous_payload.get("items", previous_payload)
        if not isinstance(previous_machine, dict):
            previous_machine = {}
        current_machine = _machine_stock_snapshot(conn, today)
        fresh = [*fresh_market, *_machine_stock_alerts(previous_machine, current_machine)]

        sent = []
        if fresh:
            body = "## 板块雷达盘中提醒\n\n" + "\n".join(f"- {item['text']}" for item in fresh)
            event = refresh_key or now.isoformat(timespec="minutes")
            digest = hashlib.sha1(
                (event + "|" + "|".join(item["key"] for item in fresh)).encode()
            ).hexdigest()[:12]
            sent.append(send_message(settings, body + _link(settings), f"stock-alert-{today}-{digest}"))

        _set_metadata(conn, market_state_key,
                      json.dumps(sorted(item["key"] for item in market_alerts), ensure_ascii=False))
        _set_metadata(conn, machine_state_key, json.dumps({
            "captured_at": now.isoformat(timespec="seconds"),
            "items": current_machine,
        }, ensure_ascii=False))
        if refresh_key:
            _set_metadata(conn, "notification_last_refresh_key", refresh_key)
        return sent


def run_close_notification_check(
    db_path: Path,
    settings: NotificationSettings,
    now: datetime | None = None,
) -> list[str]:
    now = now or datetime.now().astimezone()
    today = now.date().isoformat()
    if now.weekday() >= 5 or not db_path.exists() or now.time() < time(15, 10):
        return []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        latest_row = conn.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()
        if not latest_row or latest_row[0] != today:
            return []
        if _metadata(conn, "notification_close_date") == today:
            return []
        snapshot = _market_snapshot(conn, today)
        counts, index = snapshot["counts"], snapshot["index"]
        index_line = "上证指数：—" if not index else f"上证指数：{index['close']:.2f}（{index['pct_change']:+.2f}%）"
        body = (
            f"## {today} 收盘汇总\n\n"
            f"- {index_line}\n"
            f"- 上涨 / 平盘 / 下跌：{counts['up']} / {counts['flat']} / {counts['down']}\n"
            f"- 近似涨停 / 跌停：{counts['limit_up']} / {counts['limit_down']}\n"
            f"- 成交额：{_money(counts['amount'])}"
        )
        sent = [send_message(settings, body + _link(settings), f"stock-close-{today}")]
        _set_metadata(conn, "notification_close_date", today)
        return sent


def run_notification_check(
    db_path: Path,
    settings: NotificationSettings,
    now: datetime | None = None,
    refresh_key: str | None = None,
) -> list[str]:
    now = now or datetime.now().astimezone()
    return [
        *run_intraday_notification_check(db_path, settings, now, refresh_key),
        *run_close_notification_check(db_path, settings, now),
    ]
