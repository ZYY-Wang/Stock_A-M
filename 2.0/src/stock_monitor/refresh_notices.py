"""Persistent refresh failures shared by all dashboard processes."""
from datetime import datetime
from contextlib import contextmanager
import json
import sqlite3
import uuid


class RefreshNotices:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / 'refresh-notices.db'
        with self.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE,
                created_at TEXT NOT NULL, source TEXT NOT NULL,
                message TEXT NOT NULL, details TEXT NOT NULL)''')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def add(self, source, message, details=None, event_key=None, created_at=None):
        with self.connect() as conn:
            conn.execute('''INSERT OR IGNORE INTO notices
                (event_key,created_at,source,message,details) VALUES (?,?,?,?,?)''',
                (event_key or uuid.uuid4().hex,
                 created_at or datetime.now().astimezone().isoformat(timespec='seconds'),
                 source, message, json.dumps(details or {}, ensure_ascii=False)))
            conn.execute('DELETE FROM notices WHERE id NOT IN (SELECT id FROM notices ORDER BY id DESC LIMIT 500)')

    def list(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT id,created_at,source,message,details FROM notices ORDER BY id DESC').fetchall()
        return [dict(id=row[0], created_at=row[1], source=row[2], message=row[3],
                     details=json.loads(row[4])) for row in rows]

    def summary(self):
        with self.connect() as conn:
            count, latest = conn.execute('SELECT COUNT(*),MAX(id) FROM notices').fetchone()
        return {'notice_count': count, 'notice_latest_id': latest or 0}
