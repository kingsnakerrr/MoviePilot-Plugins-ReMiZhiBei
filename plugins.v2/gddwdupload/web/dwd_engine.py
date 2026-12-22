import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .db import data_dir

BRIDGE_DIR = Path("/media/mp_guaxiao/.gddwd-bridge")
YIYI_STATUS_FILE = BRIDGE_DIR / "yiyi-status.json"
SCRAPE_QUEUE_DB = BRIDGE_DIR / "scrape-queue.sqlite3"

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".iso",
    ".mpg", ".mpeg", ".flv", ".rmvb", ".webm", ".m2t", ".tp", ".strm",
}

QUOTA_PATTERNS = (
    "userRateLimitExceeded",
    "rateLimitExceeded",
    "quotaExceeded",
    "User rate limit exceeded",
    "Error 403",
    "Error 429",
    "429 Too Many Requests",
)


def parse_and_validate_sa_json(raw_text: str) -> Dict[str, Any]:
    obj = json.loads(raw_text)
    if not isinstance(obj, dict) or obj.get("type") != "service_account":
        raise ValueError("JSON 必须是 Google Service Account 密钥 (type = service_account)")
    if not obj.get("client_email") or not obj.get("private_key"):
        raise ValueError("JSON 缺少 client_email 或 private_key")
    return obj


def save_group_key(group_id: int, raw_text: str) -> Tuple[str, Dict[str, str]]:
    obj = parse_and_validate_sa_json(raw_text)
    gdir = os.path.join(data_dir(), "dwd_groups", str(group_id))
    os.makedirs(gdir, exist_ok=True)
    kpath = os.path.join(gdir, "key.json")
    with open(kpath, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    try:
        os.chmod(kpath, 0o600)
    except OSError:
        pass
    meta = {
        "client_email": str(obj.get("client_email") or ""),
        "client_id": str(obj.get("client_id") or ""),
        "project_id": str(obj.get("project_id") or ""),
    }
    return kpath, meta


def _write_temp_rclone_conf(key_path: str, impersonate: str, drive_id: str = "", scope: str = "drive") -> str:
    fd, path = tempfile.mkstemp(prefix="gddwd_", suffix=".conf")
    lines = [
        "[gd]",
        "type = drive",
        f"scope = {scope}",
        f"service_account_file = {key_path}",
        f"impersonate = {impersonate}",
    ]
    if drive_id:
        lines.append(f"team_drive = {drive_id}")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def list_shared_drives(key_path: str, impersonate: str) -> List[Dict[str, str]]:
    conf = _write_temp_rclone_conf(key_path, impersonate, scope="drive")
    try:
        res = subprocess.run(
            ["rclone", "--config", conf, "backend", "drives", "gd:"],
            capture_output=True, text=True, timeout=45,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone backend drives 失败")
        raw = json.loads(res.stdout or "[]")
        return [{"id": str(d.get("id") or ""), "name": str(d.get("name") or "")} for d in raw if d.get("id")]
    finally:
        try:
            os.unlink(conf)
        except OSError:
            pass


def browse_drive_dirs(key_path: str, impersonate: str, drive_id: str, path: str = "") -> List[str]:
    conf = _write_temp_rclone_conf(key_path, impersonate, drive_id=drive_id, scope="drive")
    try:
        target = f"gd:{path.strip('/')}" if path.strip("/") else "gd:"
        res = subprocess.run(
            ["rclone", "--config", conf, "lsf", "--dirs-only", target],
            capture_output=True, text=True, timeout=45,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "读取云端目录失败")
        dirs = [line.strip().rstrip("/") for line in res.stdout.splitlines() if line.strip()]
        return sorted(dirs)
    finally:
        try:
            os.unlink(conf)
        except OSError:
            pass


def test_member_access(key_path: str, impersonate: str, drive_id: str = "", dst_path: str = "") -> Tuple[bool, str]:
    try:
        if drive_id:
            conf = _write_temp_rclone_conf(key_path, impersonate, drive_id=drive_id, scope="drive")
            try:
                target = f"gd:{dst_path.strip('/')}" if dst_path.strip("/") else "gd:"
                res = subprocess.run(
                    ["rclone", "--config", conf, "lsf", "--max-depth", "1", target],
                    capture_output=True, text=True, timeout=40,
                )
                if res.returncode != 0:
                    return False, (res.stderr.strip() or "访问目标目录失败")[:240]
                return True, f"委派成功，可正常访问目标盘目录 ({dst_path or '/'})"
            finally:
                try:
                    os.unlink(conf)
                except OSError:
                    pass
        else:
            drives = list_shared_drives(key_path, impersonate)
            names = ", ".join(d["name"] for d in drives[:5])
            return True, f"委派成功，可见 {len(drives)} 个团队盘" + (f"（{names}）" if names else "")
    except Exception as e:
        return False, str(e)[:240]


def compute_md5(file_path: str) -> str:
    h = hashlib.md5()
    with open(file_path, "rb") as f:
        while True:
            buf = f.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def ensure_remote_dir(key_path: str, impersonate: str, drive_id: str, remote_dir: str) -> None:
    """Create remote directory once before concurrent uploads into the same movie folder to avoid GD duplicate dirs."""
    remote_dir = remote_dir.strip("/")
    if not remote_dir:
        return
    conf = _write_temp_rclone_conf(key_path, impersonate, drive_id=drive_id, scope="drive")
    try:
        subprocess.run(
            ["rclone", "--config", conf, "mkdir", f"gd:{remote_dir}", "--retries", "2"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        pass
    finally:
        try:
            os.unlink(conf)
        except OSError:
            pass


def verify_remote_file(key_path: str, impersonate: str, drive_id: str, remote_rel: str, expected_size: int, expected_md5: str = "") -> Tuple[bool, bool, str]:
    conf = _write_temp_rclone_conf(key_path, impersonate, drive_id=drive_id, scope="drive")
    try:
        remote_rel = remote_rel.strip("/")
        if "/" in remote_rel:
            parent, name = remote_rel.rsplit("/", 1)
            target = f"gd:{parent}"
        else:
            name = remote_rel
            target = "gd:"
        last_err = "云端未找到目标文件"
        for attempt in range(3):
            if attempt > 0:
                time.sleep(2 * attempt)
            res = subprocess.run(
                ["rclone", "--config", conf, "lsjson", target, "--files-only", "--hash-type", "md5", "--retries", "2"],
                capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                last_err = f"云端校验读取失败: {res.stderr.strip()[:120]}"
                continue
            items = [x for x in json.loads(res.stdout or "[]") if not x.get("IsDir") and x.get("Name") == name]
            if not items:
                last_err = "云端未找到目标文件"
                continue
            item = items[0]
            rsize = int(item.get("Size") or -1)
            if rsize != expected_size:
                last_err = f"大小不一致 (本地 {expected_size} vs 云端 {rsize})"
                continue
            rmd5 = str((item.get("Hashes") or {}).get("md5") or "").lower()
            if expected_md5 and rmd5:
                if rmd5 != expected_md5.lower():
                    return False, False, f"MD5 不一致 ({expected_md5[:8]} vs {rmd5[:8]})"
                return True, True, "大小与 MD5 核验通过"
            return True, False, "大小核验通过"
        return False, False, last_err
    finally:
        try:
            os.unlink(conf)
        except OSError:
            pass


def read_yiyi_status() -> Optional[Dict[str, Any]]:
    try:
        if not YIYI_STATUS_FILE.is_file():
            return None
        with YIYI_STATUS_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        age = time.time() - float(data.get("at") or 0)
        data["age_sec"] = round(max(0.0, age), 1)
        data["stale"] = age > 180
        return data
    except Exception:
        return None


def yiyi_path_state(status: Optional[Dict[str, Any]], drive_name: str, dst_path: str, rel_path: str) -> str:
    if not status or status.get("stale"):
        return "unknown"
    key_str = f"{drive_name.strip('/')}/{dst_path.strip('/')}/{rel_path.strip('/')}"
    h = hashlib.sha256(key_str.encode("utf-8")).hexdigest()
    row = (status.get("paths") or {}).get(h)
    return str(row[0]) if row else "absent"


def enqueue_yiyi_scrape(
    task_id: int,
    group_id: int,
    dst_drive_id: str,
    dst_drive_name: str,
    dst_path: str,
    rel_path: str,
    file_size: int,
    impersonate_email: str,
) -> str:
    if Path(rel_path).suffix.lower() not in VIDEO_EXTS:
        return ""
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    eid = uuid.uuid4().hex[:16]
    now = time.time()
    with closing(sqlite3.connect(SCRAPE_QUEUE_DB, timeout=15)) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS scrape_events (
                eid TEXT PRIMARY KEY,
                task_id INTEGER NOT NULL DEFAULT 0,
                group_id INTEGER NOT NULL DEFAULT 0,
                dst_drive_id TEXT NOT NULL,
                dst_drive_name TEXT NOT NULL DEFAULT 'zero',
                dst_path TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                impersonate_email TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'pending',
                yiyi_job_id INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                due REAL NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        con.execute(
            """
            INSERT INTO scrape_events(eid, task_id, group_id, dst_drive_id, dst_drive_name, dst_path, rel_path, file_size, impersonate_email, state, due, note, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '等待桥接服务提交', ?, ?)
            """,
            (eid, task_id, group_id, dst_drive_id, dst_drive_name or "zero", dst_path.strip("/"), rel_path.strip("/"), int(file_size), impersonate_email, now, now, now),
        )
        con.commit()
    return eid


def read_scrape_events(limit: int = 80) -> List[Dict[str, Any]]:
    if not SCRAPE_QUEUE_DB.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{SCRAPE_QUEUE_DB}?mode=ro", uri=True, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT * FROM scrape_events ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def query_scrape_events(
    page: int = 1,
    page_size: int = 50,
    q: str = "",
    state: str = "",
    today_only: bool = False,
) -> Dict[str, Any]:
    page = max(1, int(page or 1))
    page_size = max(10, min(200, int(page_size or 50)))
    empty = {"items": [], "total": 0, "all_total": 0, "today_count": 0, "page": page, "page_size": page_size, "pages": 1}
    if not SCRAPE_QUEUE_DB.is_file():
        return empty
    lt = time.localtime()
    today_ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    where = ["1=1"]
    params: List[Any] = []
    if q and q.strip():
        kw = f"%{q.strip()}%"
        where.append("(rel_path LIKE ? OR note LIKE ? OR CAST(COALESCE(yiyi_job_id, '') AS TEXT) LIKE ?)")
        params.extend([kw, kw, kw])
    if state and state.strip() and state.strip() != "all":
        where.append("state = ?")
        params.append(state.strip())
    if today_only:
        where.append("created_at >= ?")
        params.append(today_ts)
    w_sql = " AND ".join(where)
    try:
        with closing(sqlite3.connect(f"file:{SCRAPE_QUEUE_DB}?mode=ro", uri=True, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            all_total = int(con.execute("SELECT COUNT(*) FROM scrape_events").fetchone()[0])
            today_count = int(con.execute("SELECT COUNT(*) FROM scrape_events WHERE created_at >= ?", (today_ts,)).fetchone()[0])
            total = int(con.execute(f"SELECT COUNT(*) FROM scrape_events WHERE {w_sql}", params).fetchone()[0])
            pages = max(1, (total + page_size - 1) // page_size)
            if page > pages:
                page = pages
            offset = (page - 1) * page_size
            rows = con.execute(
                f"SELECT * FROM scrape_events WHERE {w_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [page_size, offset],
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                d["created_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(d.get("created_at") or 0)))
                items.append(d)
            return {
                "items": items,
                "total": total,
                "all_total": all_total,
                "today_count": today_count,
                "page": page,
                "page_size": page_size,
                "pages": pages,
            }
    except Exception:
        return empty


def parse_age_seconds(age_str: str) -> float:
    s = (age_str or "30s").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        return 30.0
    val = float(m.group(1))
    unit = m.group(2) or "s"
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    return val * mult


def upload_file_dwd(
    local_file: str,
    rel_path: str,
    file_size: int,
    key_path: str,
    impersonate: str,
    drive_id: str,
    dst_path: str,
    chunk_size: str,
    bwlimit: str,
    stop_event: threading.Event,
    progress_cb: Optional[Callable[[str, str], None]] = None,
) -> Tuple[str, str]:
    conf = _write_temp_rclone_conf(key_path, impersonate, drive_id=drive_id, scope="drive")
    remote_rel = f"{dst_path.strip('/')}/{rel_path.strip('/')}".strip("/")
    cmd = [
        "rclone", "--config", conf, "copyto", local_file, f"gd:{remote_rel}",
        "--drive-chunk-size", chunk_size or "128M",
        "--tpslimit", "8", "--tpslimit-burst", "8",
        "--stats", "2s", "--stats-one-line", "-v",
        "--retries", "3", "--low-level-retries", "5",
    ]
    raw_bw = str(bwlimit or "").strip()
    if raw_bw:
        low_bw = raw_bw.lower().replace("mb/s", "").replace("m/s", "").replace("mib/s", "").strip()
        if low_bw.endswith("m") and low_bw[:-1].replace(".", "", 1).isdigit():
            low_bw = low_bw[:-1]
        if low_bw.replace(".", "", 1).isdigit():
            if float(low_bw) > 0:
                cmd += ["--bwlimit", f"{low_bw}M"]
        else:
            cmd += ["--bwlimit", raw_bw]

    err_lines: List[str] = []
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        speed_re = re.compile(r"(\d+(?:\.\d+)?\s*[kMGT]?i?B/s)")
        pct_re = re.compile(r"(\d+)%")
        while True:
            if stop_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return "stopped", "任务已手动停止"
            line = proc.stdout.readline() if proc.stdout else ""
            if not line and proc.poll() is not None:
                break
            if not line:
                time.sleep(0.1)
                continue
            s = line.strip()
            if progress_cb and ("%" in s or "B/s" in s):
                sp = speed_re.search(s)
                pc = pct_re.search(s)
                progress_cb(sp.group(1) if sp else "", (pc.group(1) + "%") if pc else "")
            if any(k in s for k in ("ERROR", "Failed", "403", "429", "quota", "Limit")):
                err_lines.append(s)
                if len(err_lines) > 20:
                    err_lines.pop(0)
        rc = proc.wait()
        if rc == 0:
            return "ok", "上传完成"
        if rc in (-15, -9, 143, 137) or stop_event.is_set():
            return "stopped", "进程收到停止信号（容器重启或手动停止）"
        joined = " | ".join(err_lines[-4:])
        if any(p.lower() in joined.lower() for p in QUOTA_PATTERNS):
            return "quota", f"成员 {impersonate} 触发限流/配额上限: {joined[:200]}"
        return "error", f"rclone 退出码 {rc}: {joined[:220]}"
    finally:
        try:
            os.unlink(conf)
        except OSError:
            pass


def upload_file_yiyi(
    local_file: str,
    rel_path: str,
    file_size: int,
    yiyi_mount_path: str,
    stop_event: threading.Event,
    progress_cb: Optional[Callable[[str, str], None]] = None,
) -> Tuple[str, str]:
    if not yiyi_mount_path or not os.path.isdir(yiyi_mount_path):
        return "error", f"YiYi 挂载目录不存在: {yiyi_mount_path}"
    target = os.path.join(yiyi_mount_path, rel_path.strip("/"))
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    tmp_name = f".{os.path.basename(target)}.{uuid.uuid4().hex[:8]}.gddwd-tmp"
    tmp_path = os.path.join(parent, tmp_name)
    copied = 0
    t0 = time.monotonic()
    last_cb = t0
    try:
        with open(local_file, "rb") as src, open(tmp_path, "wb") as dst:
            while True:
                if stop_event.is_set():
                    return "stopped", "任务已手动停止"
                buf = src.read(4 * 1024 * 1024)
                if not buf:
                    break
                dst.write(buf)
                copied += len(buf)
                now = time.monotonic()
                if progress_cb and now - last_cb >= 1.5:
                    dt = max(0.1, now - t0)
                    mbps = (copied / dt) / (1024 * 1024)
                    pct = int((copied / max(1, file_size)) * 100)
                    progress_cb(f"{mbps:.1f} MiB/s", f"{min(99, pct)}%")
                    last_cb = now
            dst.flush()
            os.fsync(dst.fileno())
        if os.path.getsize(tmp_path) != file_size:
            return "error", "写入 YiYi 挂载后文件大小不一致"
        os.replace(tmp_path, target)
        return "ok", "已交接给 YiYi 原生上传与预刮削"
    except Exception as e:
        return "error", f"YiYi 写入失败: {e}"
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def prune_empty_parents(file_path: str, stop_root: str) -> None:
    root = os.path.realpath(stop_root)
    cur = os.path.dirname(os.path.realpath(file_path))
    while cur and cur != root and cur.startswith(root + os.sep):
        try:
            if not os.listdir(cur):
                os.rmdir(cur)
                cur = os.path.dirname(cur)
            else:
                break
        except OSError:
            break
