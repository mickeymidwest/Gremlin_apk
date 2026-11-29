"""Crash-safe JSON key/value file.

Every write goes to a temp file in the SAME directory, is flushed + fsynced,
chmod'ed 0o600, then os.replace()d over the real file -- so a crash or an
exception mid-write never leaves a truncated/partial store, and no temp file
is left behind. update() is an atomic read-modify-write under a lock.
"""
import json
import os
import tempfile
import threading
from pathlib import Path


class KVStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def get(self, key, default=None):
        return self.load().get(key, default)

    def set(self, key, value):
        self.update(key, lambda _old: value)

    def delete(self, key):
        with self._lock:
            data = self.load()
            if key in data:
                del data[key]
                self._write(data)

    def update(self, key, fn, default=None):
        """data[key] = fn(data.get(key, default)), atomically. Returns the new value."""
        with self._lock:
            data = self.load()
            data[key] = fn(data.get(key, default))
            self._write(data)
            return data[key]

    def _write(self, data):
        fd, tmp = tempfile.mkstemp(prefix="." + self.path.name + ".", suffix=".tmp",
                                   dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
