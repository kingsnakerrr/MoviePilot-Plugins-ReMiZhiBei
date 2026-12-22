import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

_DB_LOCK = threading.RLock()


def data_dir() -> str:
    d = os.environ.get("GD_DWD_DATA_DIR") or ("/config/gddwdupload_data" if os.path.isdir("/config") else "/tmp/gddwdupload_data")
    os.makedirs(d, exist_ok=True)
    return d


def db_path() -> str:
    return os.path.join(data_dir(), "dwd_upload.db")


@contextmanager
def get_conn():
    with _DB_LOCK:
        con = sqlite3.connect(db_path(), timeout=30, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        try:
            yield con
            con.commit()
        finally:
            con.close()


def init_db() -> None:
    with get_conn() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS dwd_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key_path TEXT NOT NULL,
                client_email TEXT NOT NULL DEFAULT '',
                client_id TEXT NOT NULL DEFAULT '',
                project_id TEXT NOT NULL DEFAULT '',
                daily_limit_gb REAL NOT NULL DEFAULT 680.0,
                cooldown_hours REAL NOT NULL DEFAULT 24.0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS dwd_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL REFERENCES dwd_groups(id) ON DELETE CASCADE,
                email TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'ready',
                cooldown_until REAL NOT NULL DEFAULT 0,
                consecutive_403 INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_tested_at TEXT NOT NULL DEFAULT '',
                last_test_ok INTEGER NOT NULL DEFAULT -1,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                UNIQUE(group_id, email)
            );

            CREATE TABLE IF NOT EXISTS dwd_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                member_id INTEGER NOT NULL REFERENCES dwd_members(id) ON DELETE CASCADE,
                bytes INTEGER NOT NULL DEFAULT 0,
                files INTEGER NOT NULL DEFAULT 1,
                recorded_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_dwd_usage_member_time ON dwd_usage(member_id, recorded_at);

            CREATE TABLE IF NOT EXISTS upload_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                group_id INTEGER REFERENCES dwd_groups(id) ON DELETE SET NULL,
                local_path TEXT NOT NULL,
                dst_drive_id TEXT NOT NULL DEFAULT '',
                dst_drive_name TEXT NOT NULL DEFAULT 'zero',
                dst_path TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'move',
                channel_mode TEXT NOT NULL DEFAULT 'dwd_first',
                yiyi_mount_path TEXT NOT NULL DEFAULT '',
                yiyi_scrape_enabled INTEGER NOT NULL DEFAULT 1,
                transfers INTEGER NOT NULL DEFAULT 5,
                chunk_size TEXT NOT NULL DEFAULT '128M',
                min_age TEXT NOT NULL DEFAULT '30s',
                bwlimit TEXT NOT NULL DEFAULT '40M',
                watch_enabled INTEGER NOT NULL DEFAULT 1,
                watch_interval INTEGER NOT NULL DEFAULT 60,
                enabled INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'idle',
                last_run_at TEXT NOT NULL DEFAULT '',
                last_message TEXT NOT NULL DEFAULT '',
                total_uploaded_files INTEGER NOT NULL DEFAULT 0,
                total_uploaded_bytes INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS transfer_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL DEFAULT 0,
                task_name TEXT NOT NULL DEFAULT '',
                rel_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                channel TEXT NOT NULL DEFAULT 'dwd',
                member_email TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ok',
                md5_verified INTEGER NOT NULL DEFAULT 0,
                scrape_eid TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_transfer_logs_created ON transfer_logs(id DESC);

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        # Schema migration for existing DBs
        cols = {r["name"] for r in con.execute("PRAGMA table_info(dwd_members)").fetchall()}
        if "consecutive_403" not in cols:
            con.execute("ALTER TABLE dwd_members ADD COLUMN consecutive_403 INTEGER NOT NULL DEFAULT 0")


def get_max_concurrent_tasks() -> int:
    with get_conn() as con:
        r = con.execute("SELECT value FROM app_settings WHERE key='max_concurrent_tasks'").fetchone()
    try:
        return max(1, min(20, int(r["value"]))) if r else 5
    except Exception:
        return 5


def set_max_concurrent_tasks(val: int) -> int:
    v = max(1, min(20, int(val)))
    with get_conn() as con:
        con.execute("INSERT OR REPLACE INTO app_settings(key, value) VALUES('max_concurrent_tasks', ?)", (str(v),))
    return v


def list_groups() -> List[Dict[str, Any]]:
    now = time.time()
    cutoff = now - 86400
    with get_conn() as con:
        groups = [dict(r) for r in con.execute("SELECT * FROM dwd_groups ORDER BY id").fetchall()]
        for g in groups:
            members = [dict(m) for m in con.execute(
                "SELECT * FROM dwd_members WHERE group_id=? ORDER BY id", (g["id"],)
            ).fetchall()]
            total_24h = 0
            ready_cnt = 0
            for m in members:
                if m["status"] == "cooling" and m["cooldown_until"] <= now:
                    con.execute("UPDATE dwd_members SET status='ready', cooldown_until=0 WHERE id=?", (m["id"],))
                    m["status"] = "ready"
                    m["cooldown_until"] = 0
                row = con.execute(
                    "SELECT COALESCE(SUM(bytes),0) AS b, COALESCE(SUM(files),0) AS f FROM dwd_usage WHERE member_id=? AND recorded_at>=?",
                    (m["id"], cutoff),
                ).fetchone()
                m["used_24h_bytes"] = int(row["b"])
                m["used_24h_files"] = int(row["f"])
                m["used_24h_gb"] = round(m["used_24h_bytes"] / (1024 ** 3), 2)
                m["limit_gb"] = float(g["daily_limit_gb"])
                m["cooldown_left_sec"] = max(0, int(m["cooldown_until"] - now)) if m["status"] == "cooling" else 0
                total_24h += m["used_24h_bytes"]
                if m["enabled"] and m["status"] == "ready" and m["used_24h_gb"] < m["limit_gb"]:
                    ready_cnt += 1
            g["members"] = members
            g["ready_members"] = ready_cnt
            g["total_members"] = len(members)
            g["used_24h_gb"] = round(total_24h / (1024 ** 3), 2)
            g["key_exists"] = os.path.isfile(g["key_path"])
            # Never expose key_path internals unnecessarily
        return groups


def get_group(group_id: int) -> Optional[Dict[str, Any]]:
    for g in list_groups():
        if g["id"] == group_id:
            return g
    return None


def pick_best_member(group_id: int, exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    exclude_ids = exclude_ids or set()
    g = get_group(group_id)
    if not g or not g["enabled"] or not g["key_exists"]:
        return None
    candidates = [
        m for m in g["members"]
        if m["enabled"]
        and m["status"] == "ready"
        and m["id"] not in exclude_ids
        and m["used_24h_gb"] < float(g["daily_limit_gb"])
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x["used_24h_bytes"], x["id"]))
    return candidates[0]


def record_member_usage(member_id: int, nbytes: int) -> None:
    with get_conn() as con:
        con.execute(
            "INSERT INTO dwd_usage(member_id, bytes, files, recorded_at) VALUES(?, ?, 1, ?)",
            (member_id, int(nbytes), time.time()),
        )
        con.execute(
            "UPDATE dwd_members SET consecutive_403=0, last_error='' WHERE id=?",
            (member_id,),
        )
        # Prune usage older than 7 days
        con.execute("DELETE FROM dwd_usage WHERE recorded_at < ?", (time.time() - 7 * 86400,))


# Custom 403/429 stepped cooldown ladder (in minutes):
# 1st=15m, 2nd=30m, 3rd=60m(1h), 4th=360m(6h), 5th=360m(6h), 6th=360m(6h), 7th+=60m(1h)
COOLDOWN_LADDER_MINUTES = (15, 30, 60, 360, 360, 360, 60)


def mark_member_cooling(member_id: int, err: str) -> int:
    """Apply stepped cooldown and return cooldown minutes."""
    with get_conn() as con:
        row = con.execute("SELECT consecutive_403 FROM dwd_members WHERE id=?", (member_id,)).fetchone()
        cnt = int((row["consecutive_403"] if row else 0) or 0) + 1
        idx = min(cnt - 1, len(COOLDOWN_LADDER_MINUTES) - 1)
        mins = COOLDOWN_LADDER_MINUTES[idx]
        until = time.time() + mins * 60.0
        con.execute(
            "UPDATE dwd_members SET status='cooling', cooldown_until=?, consecutive_403=?, last_error=? WHERE id=?",
            (until, cnt, err[:300], member_id),
        )
    return mins


def list_tasks() -> List[Dict[str, Any]]:
    with get_conn() as con:
        rows = con.execute("""
            SELECT t.*, COALESCE(g.name, '') AS group_name
            FROM upload_tasks t
            LEFT JOIN dwd_groups g ON g.id = t.group_id
            ORDER BY t.id
        """).fetchall()
        return [dict(r) for r in rows]


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as con:
        r = con.execute("""
            SELECT t.*, COALESCE(g.name, '') AS group_name
            FROM upload_tasks t
            LEFT JOIN dwd_groups g ON g.id = t.group_id
            WHERE t.id = ?
        """, (task_id,)).fetchone()
        return dict(r) if r else None


def add_transfer_log(
    task_id: int,
    task_name: str,
    rel_path: str,
    file_size: int,
    channel: str,
    member_email: str,
    status: str,
    md5_verified: bool = False,
    scrape_eid: str = "",
    message: str = "",
) -> None:
    with get_conn() as con:
        con.execute("""
            INSERT INTO transfer_logs(task_id, task_name, rel_path, file_size, channel, member_email, status, md5_verified, scrape_eid, message)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (task_id, task_name, rel_path, int(file_size), channel, member_email, status, 1 if md5_verified else 0, scrape_eid, message[:400]))
        con.execute("DELETE FROM transfer_logs WHERE id NOT IN (SELECT id FROM transfer_logs ORDER BY id DESC LIMIT 10000)")
