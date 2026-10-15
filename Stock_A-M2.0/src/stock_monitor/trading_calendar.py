"""Cached A-share trading calendar used only for automatic scheduling."""
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from threading import Lock


class TradingCalendar:
    def __init__(self, directory: Path, loader=None):
        self.path = directory / 'a-share-trading-calendar.json'
        self.loader = loader or self._fetch
        self.lock = Lock()
        self.dates = set()
        self.first = None
        self.last = None
        self.retry_after = None
        self._load()

    @staticmethod
    def _fetch():
        import akshare as ak
        return [str(value) for value in ak.tool_trade_date_hist_sina()['trade_date']]

    def _load(self):
        try:
            payload = json.loads(self.path.read_text())
            values = payload['dates']
            if not isinstance(values, list) or not values:
                return
            self.dates = set(values)
            self.first = date.fromisoformat(min(values))
            self.last = date.fromisoformat(max(values))
        except (OSError, KeyError, TypeError, ValueError):
            return

    def refresh(self):
        with self.lock:
            values = sorted(set(self.loader()))
            if not values:
                raise ValueError('交易日历为空')
            first, last = date.fromisoformat(values[0]), date.fromisoformat(values[-1])
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps({
                'fetched_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                'first': first.isoformat(),
                'last': last.isoformat(),
                'dates': values,
            }, ensure_ascii=False))
            temporary.replace(self.path)
            self.dates, self.first, self.last = set(values), first, last
            self.retry_after = None

    def is_trading_day(self, value: date):
        if self.first is not None and self.first <= value <= self.last:
            return value.isoformat() in self.dates
        now = datetime.now().astimezone()
        if self.retry_after is not None and now < self.retry_after:
            return False
        try:
            self.refresh()
            return self.first <= value <= self.last and value.isoformat() in self.dates
        except Exception:
            self.retry_after = now + timedelta(hours=1)
            return False
