import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .db import (
    data_dir,
    get_conn,
    get_group,
    get_max_concurrent_tasks,
    get_task,
    init_db,
    list_groups,
    list_tasks,
    set_max_concurrent_tasks,
)
from .dwd_engine import (
    browse_drive_dirs,
    list_shared_drives,
    query_scrape_events,
    read_scrape_events,
    read_yiyi_status,
    save_group_key,
    test_member_access,
)
from .runner import get_live_state, is_task_running, start_task, stop_task
from .self_updater import apply_github_update, check_github_update

PLUGIN_VERSION = "2.0.4"

init_db()

app = FastAPI(title="DWD群组上传_惹咪之北", docs_url=None, redoc_url=None)

COOKIE_NAME = "gddwd_mp_sess"
SESSION_TTL = 24 * 3600

DENY_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>访问被拒绝</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1020;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}
.card{max-width:460px;padding:32px;border-radius:16px;background:#131b31;border:1px solid #263354;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,.45);}
h2{margin:0 0 12px;color:#f87171;font-size:20px;}
p{margin:0;color:#94a3b8;line-height:1.7;font-size:14px;}
</style></head><body><div class="card">
<h2>⛔ 访问被拒绝 (403)</h2>
<p>本控制台已启用 <strong>仅限 MoviePilot 插件页免密直达</strong> 策略。<br>请在 MoviePilot → 插件 →「DWD群组上传_惹咪之北」中点击打开按钮进入，不接受直接端口访问。</p>
</div></body></html>"""


def _secret_key() -> bytes:
    path = os.path.join(data_dir(), ".secret_key")
    if not os.path.exists(path):
        key = secrets.token_hex(32).encode("utf-8")
        with open(path, "wb") as f:
            f.write(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return key
    with open(path, "rb") as f:
        return f.read().strip()


def _verify_ticket(token: str, prefix: str) -> bool:
    if not token or "." not in token:
        return False
    try:
        raw, sig = token.split(".", 1)
        expected = hmac.new(_secret_key(), (prefix + raw).encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
        return int(payload.get("exp") or 0) > int(time.time())
    except Exception:
        return False


def _make_session_cookie() -> str:
    payload = {"exp": int(time.time()) + SESSION_TTL, "nonce": secrets.token_hex(8)}
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("utf-8")
    sig = hmac.new(_secret_key(), ("sess:" + raw).encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


@app.middleware("http")
async def mp_only_auth_middleware(request: Request, call_next):
    sso = request.query_params.get("sso") or ""
    if sso and _verify_ticket(sso, "mp-sso:"):
        sess = _make_session_cookie()
        resp = RedirectResponse(url="/", status_code=302)
        resp.set_cookie(COOKIE_NAME, sess, max_age=SESSION_TTL, httponly=True, samesite="lax", path="/")
        return resp

    sess_cookie = request.cookies.get(COOKIE_NAME) or ""
    if not _verify_ticket(sess_cookie, "sess:"):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "拒绝访问：请从 MoviePilot 插件页面打开本控制台"}, status_code=403)
        return HTMLResponse(DENY_HTML, status_code=403)

    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
async def index_page(request: Request):
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        html = f.read()
    api_base = request.headers.get("X-GDDWD-Base", "")
    inject = f'<script>window.__API_PREFIX__ = {json.dumps(api_base)};</script>'
    html = html.replace("<head>", "<head>\n" + inject, 1)
    return HTMLResponse(html)


@app.get("/api/overview")
def api_overview():
    groups = list_groups()
    tasks = list_tasks()
    live = get_live_state()
    yiyi = read_yiyi_status()
    scrapes = read_scrape_events(30)

    total_members = sum(g["total_members"] for g in groups)
    ready_members = sum(g["ready_members"] for g in groups)
    used_24h_gb = round(sum(g["used_24h_gb"] for g in groups), 2)
    cap_24h_gb = round(sum(g["total_members"] * float(g["daily_limit_gb"]) for g in groups), 1)

    for t in tasks:
        t["running"] = t["id"] in live
        t["live"] = live.get(t["id"])

    return {
        "dwd_summary": {
            "groups": len(groups),
            "total_members": total_members,
            "ready_members": ready_members,
            "used_24h_gb": used_24h_gb,
            "cap_24h_gb": cap_24h_gb,
        },
        "groups": groups,
        "tasks": tasks,
        "live": list(live.values()),
        "yiyi": yiyi,
        "recent_scrape_events": scrapes[:15],
        "settings": {"max_concurrent_tasks": get_max_concurrent_tasks()},
    }


@app.get("/api/settings")
def api_get_settings():
    return {"max_concurrent_tasks": get_max_concurrent_tasks()}


@app.put("/api/settings")
def api_update_settings(payload: Dict[str, Any] = Body(...)):
    val = int(payload.get("max_concurrent_tasks") or 5)
    saved = set_max_concurrent_tasks(val)
    return {"max_concurrent_tasks": saved}


@app.get("/api/groups")
def api_list_groups():
    return {"items": list_groups()}


@app.post("/api/groups")
async def api_create_group(
    name: str = Form(...),
    daily_limit_gb: float = Form(680.0),
    cooldown_hours: float = Form(24.0),
    members_text: str = Form(""),
    json_text: str = Form(""),
    key_file: Optional[UploadFile] = File(None),
):
    raw_json = json_text.strip()
    if key_file is not None:
        raw_json = (await key_file.read()).decode("utf-8", errors="strict")
    if not raw_json:
        raise HTTPException(400, "请上传 DWD Service Account .json 文件或粘贴 JSON 内容")

    with get_conn() as con:
        cur = con.execute(
            "INSERT INTO dwd_groups(name, key_path, daily_limit_gb, cooldown_hours) VALUES(?, '', ?, ?)",
            (name.strip() or "DWD群组", float(daily_limit_gb), float(cooldown_hours)),
        )
        gid = cur.lastrowid

    try:
        kpath, meta = save_group_key(gid, raw_json)
    except Exception as e:
        with get_conn() as con:
            con.execute("DELETE FROM dwd_groups WHERE id=?", (gid,))
        raise HTTPException(400, str(e))

    with get_conn() as con:
        con.execute(
            "UPDATE dwd_groups SET key_path=?, client_email=?, client_id=?, project_id=? WHERE id=?",
            (kpath, meta["client_email"], meta["client_id"], meta["project_id"], gid),
        )
        added = 0
        for line in members_text.replace(",", "\n").splitlines():
            em = line.strip()
            if em and "@" in em:
                con.execute("INSERT OR IGNORE INTO dwd_members(group_id, email) VALUES(?, ?)", (gid, em))
                added += 1

    return {"id": gid, "added_members": added, "group": get_group(gid)}


@app.put("/api/groups/{group_id}")
def api_update_group(group_id: int, payload: Dict[str, Any] = Body(...)):
    g = get_group(group_id)
    if not g:
        raise HTTPException(404, "群组不存在")
    with get_conn() as con:
        con.execute(
            "UPDATE dwd_groups SET name=?, daily_limit_gb=?, cooldown_hours=?, enabled=? WHERE id=?",
            (
                str(payload.get("name") or g["name"]).strip(),
                float(payload.get("daily_limit_gb") or g["daily_limit_gb"]),
                float(payload.get("cooldown_hours") or g["cooldown_hours"]),
                1 if payload.get("enabled", g["enabled"]) else 0,
                group_id,
            ),
        )
    return {"group": get_group(group_id)}


@app.delete("/api/groups/{group_id}")
def api_delete_group(group_id: int):
    g = get_group(group_id)
    if not g:
        raise HTTPException(404, "群组不存在")
    with get_conn() as con:
        con.execute("DELETE FROM dwd_groups WHERE id=?", (group_id,))
    try:
        if os.path.isfile(g["key_path"]):
            os.unlink(g["key_path"])
    except OSError:
        pass
    return {"ok": True}


@app.post("/api/groups/{group_id}/members")
def api_add_members(group_id: int, payload: Dict[str, Any] = Body(...)):
    if not get_group(group_id):
        raise HTTPException(404, "群组不存在")
    raw = str(payload.get("emails") or "")
    added = []
    with get_conn() as con:
        for line in raw.replace(",", "\n").replace(";", "\n").splitlines():
            em = line.strip()
            if em and "@" in em:
                con.execute("INSERT OR IGNORE INTO dwd_members(group_id, email) VALUES(?, ?)", (group_id, em))
                added.append(em)
    return {"added": added, "group": get_group(group_id)}


@app.put("/api/members/{member_id}")
def api_update_member(member_id: int, payload: Dict[str, Any] = Body(...)):
    with get_conn() as con:
        row = con.execute("SELECT * FROM dwd_members WHERE id=?", (member_id,)).fetchone()
        if not row:
            raise HTTPException(404, "成员不存在")
        enabled = 1 if payload.get("enabled", row["enabled"]) else 0
        if payload.get("clear_cooldown"):
            con.execute(
                "UPDATE dwd_members SET enabled=?, status='ready', cooldown_until=0, consecutive_403=0, last_error='' WHERE id=?",
                (enabled, member_id),
            )
        else:
            con.execute("UPDATE dwd_members SET enabled=? WHERE id=?", (enabled, member_id))
    return {"ok": True}


@app.delete("/api/members/{member_id}")
def api_delete_member(member_id: int):
    with get_conn() as con:
        con.execute("DELETE FROM dwd_members WHERE id=?", (member_id,))
    return {"ok": True}


@app.post("/api/members/{member_id}/test")
def api_test_member(member_id: int, payload: Dict[str, Any] = Body(default={})):
    with get_conn() as con:
        m = con.execute("SELECT * FROM dwd_members WHERE id=?", (member_id,)).fetchone()
        if not m:
            raise HTTPException(404, "成员不存在")
        g = con.execute("SELECT * FROM dwd_groups WHERE id=?", (m["group_id"],)).fetchone()
    ok, msg = test_member_access(
        g["key_path"],
        m["email"],
        str(payload.get("drive_id") or ""),
        str(payload.get("dst_path") or ""),
    )
    with get_conn() as con:
        con.execute(
            "UPDATE dwd_members SET last_tested_at=datetime('now','localtime'), last_test_ok=?, last_error=? WHERE id=?",
            (1 if ok else 0, "" if ok else msg, member_id),
        )
    return {"ok": ok, "message": msg}


@app.get("/api/groups/{group_id}/drives")
def api_group_drives(group_id: int):
    g = get_group(group_id)
    if not g or not g["key_exists"]:
        raise HTTPException(400, "群组不存在或密钥缺失")
    members = [m for m in g["members"] if m["enabled"]] or g["members"]
    if not members:
        raise HTTPException(400, "请先给该群组添加至少 1 个成员邮箱")
    try:
        drives = list_shared_drives(g["key_path"], members[0]["email"])
        return {"items": drives, "member_used": members[0]["email"]}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/groups/{group_id}/browse")
def api_group_browse(group_id: int, drive_id: str = Query(...), path: str = Query("")):
    g = get_group(group_id)
    if not g or not g["key_exists"]:
        raise HTTPException(400, "群组不存在或密钥缺失")
    members = [m for m in g["members"] if m["enabled"]] or g["members"]
    if not members:
        raise HTTPException(400, "请先给该群组添加至少 1 个成员邮箱")
    try:
        dirs = browse_drive_dirs(g["key_path"], members[0]["email"], drive_id, path)
        return {"path": path.strip("/"), "dirs": dirs}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/local/browse")
def api_local_browse(path: str = Query("/media")):
    p = os.path.abspath(path or "/media")
    if not os.path.isdir(p):
        raise HTTPException(400, f"目录不存在: {p}")
    dirs = []
    try:
        for entry in sorted(os.scandir(p), key=lambda e: e.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": entry.path})
    except PermissionError:
        pass
    parent = os.path.dirname(p) if p != "/" else "/"
    return {"path": p, "parent": parent, "dirs": dirs}


@app.get("/api/tasks")
def api_list_tasks():
    live = get_live_state()
    items = list_tasks()
    for t in items:
        t["running"] = t["id"] in live
        t["live"] = live.get(t["id"])
    return {"items": items}


def _norm_bwlimit_mb(val, default="40"):
    s = str(default if val is None else val).strip()
    if not s:
        return ""
    s = s.lower().replace("mb/s", "").replace("m/s", "").replace("mib/s", "").strip()
    if s.endswith("m") and s[:-1].replace(".", "", 1).isdigit():
        s = s[:-1]
    if s.replace(".", "", 1).isdigit():
        num = float(s)
        if num <= 0:
            return ""
        return str(int(num)) if num.is_integer() else str(num)
    return s


@app.post("/api/tasks")
def api_create_task(payload: Dict[str, Any] = Body(...)):
    name = str(payload.get("name") or "").strip()
    local_path = str(payload.get("local_path") or "").strip()
    if not name or not local_path:
        raise HTTPException(400, "任务名称和本地目录不能为空")
    with get_conn() as con:
        cur = con.execute(
            """
            INSERT INTO upload_tasks(
                name, group_id, local_path, dst_drive_id, dst_drive_name, dst_path,
                mode, channel_mode, yiyi_mount_path, yiyi_scrape_enabled,
                transfers, chunk_size, min_age, bwlimit, watch_enabled, watch_interval, enabled
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                payload.get("group_id") or None,
                local_path,
                str(payload.get("dst_drive_id") or "").strip(),
                str(payload.get("dst_drive_name") or "zero").strip(),
                str(payload.get("dst_path") or "").strip().strip("/"),
                str(payload.get("mode") or "move"),
                str(payload.get("channel_mode") or "dwd_first"),
                str(payload.get("yiyi_mount_path") or "").strip(),
                1 if payload.get("yiyi_scrape_enabled", True) else 0,
                int(payload.get("transfers") or 5),
                str(payload.get("chunk_size") or "128M"),
                str(payload.get("min_age") or "30s"),
                _norm_bwlimit_mb(payload.get("bwlimit") if "bwlimit" in payload else "40", default="40"),
                1 if payload.get("watch_enabled", True) else 0,
                max(15, int(payload.get("watch_interval") or 60)),
                1 if payload.get("enabled", True) else 0,
            ),
        )
        tid = cur.lastrowid
    return {"id": tid, "task": get_task(tid)}


@app.put("/api/tasks/{task_id}")
def api_update_task(task_id: int, payload: Dict[str, Any] = Body(...)):
    t = get_task(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    with get_conn() as con:
        con.execute(
            """
            UPDATE upload_tasks SET
                name=?, group_id=?, local_path=?, dst_drive_id=?, dst_drive_name=?, dst_path=?,
                mode=?, channel_mode=?, yiyi_mount_path=?, yiyi_scrape_enabled=?,
                transfers=?, chunk_size=?, min_age=?, bwlimit=?, watch_enabled=?, watch_interval=?, enabled=?
            WHERE id=?
            """,
            (
                str(payload.get("name", t["name"])).strip(),
                payload.get("group_id", t["group_id"]) or None,
                str(payload.get("local_path", t["local_path"])).strip(),
                str(payload.get("dst_drive_id", t["dst_drive_id"])).strip(),
                str(payload.get("dst_drive_name", t["dst_drive_name"])).strip(),
                str(payload.get("dst_path", t["dst_path"])).strip().strip("/"),
                str(payload.get("mode", t["mode"])),
                str(payload.get("channel_mode", t["channel_mode"])),
                str(payload.get("yiyi_mount_path", t["yiyi_mount_path"])).strip(),
                1 if payload.get("yiyi_scrape_enabled", t["yiyi_scrape_enabled"]) else 0,
                int(payload.get("transfers", t["transfers"]) or 3),
                str(payload.get("chunk_size", t["chunk_size"]) or "64M"),
                str(payload.get("min_age", t["min_age"]) or "30s"),
                _norm_bwlimit_mb(payload.get("bwlimit", t["bwlimit"]), default=""),
                1 if payload.get("watch_enabled", t["watch_enabled"]) else 0,
                max(15, int(payload.get("watch_interval", t["watch_interval"]) or 60)),
                1 if payload.get("enabled", t["enabled"]) else 0,
                task_id,
            ),
        )
    return {"task": get_task(task_id)}


@app.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: int):
    stop_task(task_id)
    with get_conn() as con:
        con.execute("DELETE FROM upload_tasks WHERE id=?", (task_id,))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/run")
def api_run_task(task_id: int):
    if not get_task(task_id):
        raise HTTPException(404, "任务不存在")
    started, reason = start_task(task_id)
    if not started and reason != "任务已在运行中":
        raise HTTPException(409, reason)
    return {"started": started, "running": is_task_running(task_id), "message": reason}


@app.post("/api/tasks/{task_id}/stop")
def api_stop_task(task_id: int):
    return {"stopped": stop_task(task_id)}


@app.get("/api/logs")
def api_logs(limit: int = Query(100)):
    with get_conn() as con:
        rows = [
            dict(r)
            for r in con.execute("SELECT * FROM transfer_logs ORDER BY id DESC LIMIT ?", (min(300, max(10, limit)),)).fetchall()
        ]
    return {
        "transfers": rows,
        "scrape_queue": read_scrape_events(80),
        "yiyi": read_yiyi_status(),
    }


@app.get("/api/logs/scrapes")
def api_logs_scrapes(
    page: int = Query(1),
    page_size: int = Query(50),
    q: str = Query(""),
    state: str = Query("all"),
    today_only: bool = Query(False),
):
    return query_scrape_events(page=page, page_size=page_size, q=q, state=state, today_only=today_only)


@app.get("/api/logs/transfers")
def api_logs_transfers(
    page: int = Query(1),
    page_size: int = Query(50),
    q: str = Query(""),
    status: str = Query("all"),
    channel: str = Query("all"),
    today_only: bool = Query(False),
):
    page = max(1, int(page or 1))
    page_size = max(10, min(200, int(page_size or 50)))
    today_prefix = time.strftime("%Y-%m-%d", time.localtime())
    where = ["1=1"]
    params = []
    if q and q.strip():
        kw = f"%{q.strip()}%"
        where.append("(rel_path LIKE ? OR member_email LIKE ? OR task_name LIKE ? OR message LIKE ?)")
        params.extend([kw, kw, kw, kw])
    if status and status.strip() != "all":
        where.append("status = ?")
        params.append(status.strip())
    if channel and channel.strip() != "all":
        where.append("channel = ?")
        params.append(channel.strip())
    if today_only:
        where.append("created_at >= ?")
        params.append(today_prefix + " 00:00:00")
    w_sql = " AND ".join(where)
    with get_conn() as con:
        all_row = con.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='ok' THEN file_size ELSE 0 END), 0) FROM transfer_logs").fetchone()
        today_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='ok' THEN file_size ELSE 0 END), 0) FROM transfer_logs WHERE created_at >= ?",
            (today_prefix + " 00:00:00",),
        ).fetchone()
        total = int(con.execute(f"SELECT COUNT(*) FROM transfer_logs WHERE {w_sql}", params).fetchone()[0])
        pages = max(1, (total + page_size - 1) // page_size)
        if page > pages:
            page = pages
        offset = (page - 1) * page_size
        rows = [
            dict(r)
            for r in con.execute(
                f"SELECT * FROM transfer_logs WHERE {w_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [page_size, offset],
            ).fetchall()
        ]
    return {
        "items": rows,
        "total": total,
        "all_total": int(all_row[0]),
        "all_bytes": int(all_row[1]),
        "today_count": int(today_row[0]),
        "today_bytes": int(today_row[1]),
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


@app.get("/api/update/check")
def api_update_check():
    try:
        return check_github_update("GdDwdUpload", PLUGIN_VERSION)
    except Exception as e:
        raise HTTPException(502, f"检查 GitHub 更新失败: {e}")


@app.post("/api/update/apply")
def api_update_apply():
    try:
        plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        res = apply_github_update("gddwdupload", plugin_dir)
        active_files = sum(len(v.get("active_files") or []) for v in get_live_state().values())
        if active_files > 0:
            res["message"] = (
                f"已更新 {res.get('updated_files', 0)} 个文件（页面刷新即生效，不中断当前上传）；"
                f"检测到有 {active_files} 个文件正在上传，后端代码将在上传空闲后重启 MoviePilot 生效。"
            )
        return res
    except Exception as e:
        raise HTTPException(500, f"执行一键更新失败: {e}")
