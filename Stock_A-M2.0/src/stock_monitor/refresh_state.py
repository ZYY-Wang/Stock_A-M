"""Shared refresh status and an OS lock for services using the same data directory."""
import json
import os
from pathlib import Path
import tempfile


class RefreshState:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.status_path = directory / 'refresh-status.json'
        self.lock_path = directory / 'refresh.lock'
        self.handle = None

    def acquire(self):
        handle = self.lock_path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b'0')
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self):
        if self.handle is not None:
            if os.name == 'nt':
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None

    def read(self):
        try:
            value = json.loads(self.status_path.read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def write(self, value):
        """Readers always see a complete JSON snapshot, including during refresh."""
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=self.status_path.parent, delete=False
            ) as stream:
                temporary = stream.name
                json.dump(value, stream, ensure_ascii=False)
            os.replace(temporary, self.status_path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
