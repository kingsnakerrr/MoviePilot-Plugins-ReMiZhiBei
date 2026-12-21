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
            "cooldown_until REAL NOT NULL DEFAULT 0, "
            "extra_interval REAL NOT NULL DEFAULT 0, "
            "clean_streak INTEGER NOT NULL DEFAULT 0)"
        )
        cols = {r[1] for r in connection.execute("PRAGMA table_info(state)").fetchall()}
        if "extra_interval" not in cols:
            connection.execute("ALTER TABLE state ADD COLUMN extra_interval REAL NOT NULL DEFAULT 0")
        if "clean_streak" not in cols:
            connection.execute("ALTER TABLE state ADD COLUMN clean_streak INTEGER NOT NULL DEFAULT 0")
        connection.execute("INSERT OR IGNORE INTO state (id) VALUES (1)")
        connection.commit()
        return connection

    def reserve(self, interval_seconds=25, max_wait_seconds=180):
        """Reserve one request slot atomically with adaptive dynamic backoff."""
        slot_at = 0.0
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                last_at, cooldown_until, extra_interval, clean_streak = connection.execute(
                    "SELECT last_at, cooldown_until, extra_interval, clean_streak FROM state WHERE id = 1"
                ).fetchone()
                now = time.time()
                if now < cooldown_until:
                    raise PTCoordinatorError(
                        f"馒头站限流冷却至 {time.strftime('%Y-%m-%d %H:%M', time.localtime(cooldown_until))}"
                    )
                extra = max(0.0, float(extra_interval or 0.0))
                streak = int(clean_streak or 0) + 1
                if streak >= 25 and extra > 0:
                    extra = max(0.0, extra - 5.0)
                    streak = 0
                eff_interval = max(0.0, float(interval_seconds)) + extra
                slot_at = max(now, float(last_at or 0) + eff_interval)
                if max_wait_seconds and (slot_at - now) > float(max_wait_seconds):
                    raise PTCoordinatorError("PT 请求队列繁忙，稍后重试")
                connection.execute(
                    "UPDATE state SET last_at = ?, extra_interval = ?, clean_streak = ? WHERE id = 1",
                    (slot_at, extra, streak),
                )
        except sqlite3.Error as err:
            raise PTCoordinatorError(f"PT 请求协调器不可用：{type(err).__name__}") from err

        delay = slot_at - time.time()
        if delay > 0:
            time.sleep(delay)

    def cool_down(self, seconds=3600):
        """Record rate-limit hit, pause for cooldown, and step up adaptive interval (+12s up to +50s)."""
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT extra_interval FROM state WHERE id = 1").fetchone()
                cur_extra = float(row[0] or 0.0) if row else 0.0
                new_extra = min(50.0, cur_extra + 12.0)
                until = time.time() + max(60, float(seconds))
                connection.execute(
                    "UPDATE state SET cooldown_until = MAX(cooldown_until, ?), extra_interval = ?, clean_streak = 0 WHERE id = 1",
                    (until, new_extra),
                )
        except sqlite3.Error as err:
            raise PTCoordinatorError(f"PT 冷却状态写入失败：{type(err).__name__}") from err
