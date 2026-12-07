"""Coordinate PT requests made by independently scheduled MoviePilot plugins."""

import sqlite3
import time
from contextlib import closing


class PTCoordinatorError(RuntimeError):
    pass


class PTCoordinator:
    def __init__(self, path="/config/pt-search-coordinator.sqlite"):
        self.path = path

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "last_at REAL NOT NULL DEFAULT 0, "
            "cooldown_until REAL NOT NULL DEFAULT 0)"
        )
        connection.execute("INSERT OR IGNORE INTO state (id) VALUES (1)")
        connection.commit()
        return connection

    def reserve(self, interval_seconds=35, max_wait_seconds=120):
        """Reserve one request slot atomically across plugin instances and processes.

        Releases the SQLite write lock BEFORE sleeping so concurrent plugins/threads
        do not block each other or trigger database-is-locked errors.
        """
        slot_at = 0.0
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                last_at, cooldown_until = connection.execute(
                    "SELECT last_at, cooldown_until FROM state WHERE id = 1"
                ).fetchone()
                now = time.time()
                if now < cooldown_until:
                    raise PTCoordinatorError(
                        f"馒头站限流冷却至 {time.strftime('%Y-%m-%d %H:%M', time.localtime(cooldown_until))}"
                    )
                slot_at = max(now, float(last_at or 0) + max(0, float(interval_seconds)))
                if max_wait_seconds and (slot_at - now) > float(max_wait_seconds):
                    raise PTCoordinatorError("PT 请求队列繁忙，稍后重试")
                connection.execute("UPDATE state SET last_at = ? WHERE id = 1", (slot_at,))
        except sqlite3.Error as err:
            raise PTCoordinatorError(f"PT 请求协调器不可用：{type(err).__name__}") from err

        delay = slot_at - time.time()
        if delay > 0:
            time.sleep(delay)

    def cool_down(self, seconds=3600):
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE state SET cooldown_until = max(cooldown_until, ?) WHERE id = 1",
                    (time.time() + seconds,),
                )
        except sqlite3.Error as err:
            raise PTCoordinatorError(f"PT 请求协调器不可用：{type(err).__name__}") from err
