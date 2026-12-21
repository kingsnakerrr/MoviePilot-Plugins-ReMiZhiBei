import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from .db import (
    add_transfer_log,
    get_conn,
    get_group,
    get_max_concurrent_tasks,
    get_task,
    list_tasks,
    mark_member_cooling,
    pick_best_member,
    record_member_usage,
)
from .dwd_engine import (
    compute_md5,
    enqueue_yiyi_scrape,
    ensure_remote_dir,
    parse_age_seconds,
    prune_empty_parents,
    read_yiyi_status,
    upload_file_dwd,
    upload_file_yiyi,
    verify_remote_file,
    yiyi_path_state,
)

_STATE_LOCK = threading.RLock()
_MEMBER_LOCK = threading.RLock()
_MKDIR_LOCK = threading.RLock()
_ENSURED_DIRS: Dict[str, float] = {}
_ACTIVE_TASKS: Dict[int, Dict[str, Any]] = {}
_MEMBER_INFLIGHT: Dict[int, int] = {}
_STOP_EVENTS: Dict[int, threading.Event] = {}
_LAST_SCAN: Dict[int, float] = {}
_WATCHER_STOP = threading.Event()
_WATCHER_THREAD: Optional[threading.Thread] = None


def get_live_state() -> Dict[int, Dict[str, Any]]:
    with _STATE_LOCK:
        out = {}
        for k, v in _ACTIVE_TASKS.items():
            item = dict(v)
            if isinstance(item.get("active_files"), dict):
                item["active_files"] = list(item["active_files"].values())
            out[k] = item
        return out


def is_task_running(task_id: int) -> bool:
    with _STATE_LOCK:
        return task_id in _ACTIVE_TASKS


def _set_live(task_id: int, **kwargs) -> None:
    with _STATE_LOCK:
        st = _ACTIVE_TASKS.setdefault(task_id, {})
        st.update(kwargs)
        st["updated_at"] = time.time()


def _set_file_live(task_id: int, rel: str, info: Optional[Dict[str, Any]]) -> None:
    with _STATE_LOCK:
        st = _ACTIVE_TASKS.get(task_id)
        if not st:
            return
        af = st.setdefault("active_files", {})
        if info is None:
            af.pop(rel, None)
        else:
            cur = af.setdefault(rel, {"file": os.path.basename(rel), "rel": rel})
            cur.update(info)
        # Keep summary fields for backward compatibility
        if af:
            first = next(iter(af.values()))
            st["current_file"] = first.get("rel", "")
            st["channel"] = first.get("channel", "")
            st["member"] = first.get("member", "")
            st["speed"] = first.get("speed", "")
            st["progress"] = first.get("progress", "")
            st["active_count"] = len(af)
        else:
            st["active_count"] = 0
        st["updated_at"] = time.time()


def _pick_and_reserve_member(group_id: int, exclude_ids: set) -> Optional[Dict[str, Any]]:
    """Pick an available member spreading concurrent transfers across members."""
    with _MEMBER_LOCK:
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
        candidates.sort(key=lambda x: (_MEMBER_INFLIGHT.get(x["id"], 0), x["used_24h_bytes"], x["id"]))
        chosen = candidates[0]
        _MEMBER_INFLIGHT[chosen["id"]] = _MEMBER_INFLIGHT.get(chosen["id"], 0) + 1
        return chosen


def _release_member(member_id: int) -> None:
    with _MEMBER_LOCK:
        cur = _MEMBER_INFLIGHT.get(member_id, 0)
        if cur <= 1:
            _MEMBER_INFLIGHT.pop(member_id, None)
        else:
            _MEMBER_INFLIGHT[member_id] = cur - 1


def _update_task_db(task_id: int, status: str, msg: str, add_files: int = 0, add_bytes: int = 0) -> None:
    with get_conn() as con:
        con.execute(
            """
            UPDATE upload_tasks
            SET status=?, last_run_at=datetime('now','localtime'), last_message=?,
                total_uploaded_files=total_uploaded_files+?, total_uploaded_bytes=total_uploaded_bytes+?
            WHERE id=?
            """,
            (status, msg[:300], add_files, add_bytes, task_id),
        )


def _scan_eligible_files(local_path: str, min_age_sec: float) -> List[Dict[str, Any]]:
    if not local_path or not os.path.isdir(local_path):
        return []
    now = time.time()
    out: List[Dict[str, Any]] = []
    for root, dirs, files in os.walk(local_path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.startswith(".") or fname.endswith((".!qB", ".part", ".tmp", ".gddwd-tmp")):
                continue
            full = os.path.join(root, fname)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            if (now - st.st_mtime) < min_age_sec:
                continue
            rel = os.path.relpath(full, local_path).replace("\\", "/")
            out.append({"full": full, "rel": rel, "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: x["mtime"])
    return out


def _yiyi_channel_available(yiyi_status: Optional[Dict[str, Any]], mount_path: str) -> bool:
    if not mount_path or not os.path.isdir(mount_path):
        return False
    if not yiyi_status or yiyi_status.get("stale"):
        return False
    return int(yiyi_status.get("ready") or 0) > 0 or int(yiyi_status.get("expired") or 0) > 0


def _run_task_worker(task_id: int) -> None:
    try:
        stop_ev = _STOP_EVENTS[task_id]
        task = get_task(task_id)
        if not task:
            return
        tname = task["name"]
        local_path = task["local_path"]
        min_age_sec = parse_age_seconds(task.get("min_age") or "30s")
        mode = task.get("mode") or "move"
        channel_mode = task.get("channel_mode") or "dwd_first"
        group_id = task.get("group_id")
        max_workers = max(1, min(16, int(task.get("transfers") or 3)))

        _set_live(
            task_id,
            name=tname,
            state="scanning",
            current_file="",
            speed="",
            progress="",
            channel="",
            member="",
            active_files={},
            active_count=0,
            max_workers=max_workers,
            done_count=0,
            total_count=0,
        )
        _update_task_db(task_id, "running", "正在扫描本地待上传文件...")

        files = _scan_eligible_files(local_path, min_age_sec)
        if not files:
            _update_task_db(task_id, "idle", "本地目录暂无待上传文件")
            return

        _set_live(task_id, total_count=len(files), state="uploading")
        counters_lock = threading.Lock()
        counters = {"ok": 0, "fail": 0, "done": 0}

        def _process_one(f: Dict[str, Any]) -> None:
            if stop_ev.is_set():
                return
            full = f["full"]
            rel = f["rel"]
            size = f["size"]
            if not os.path.isfile(full):
                return
            try:
                st2 = os.stat(full)
                if st2.st_size != size or st2.st_mtime != f["mtime"]:
                    return
            except OSError:
                return

            yiyi_status = read_yiyi_status()
            pstate = yiyi_path_state(yiyi_status, task.get("dst_drive_name") or "zero", task.get("dst_path") or "", rel)
            if pstate == "busy":
                add_transfer_log(task_id, tname, rel, size, "yiyi", "", "skipped", False, "", "YiYi 原生正在上传该文件，已跳过防抢传")
                return

            if channel_mode == "dwd_only":
                channels = ["dwd"]
            elif channel_mode == "yiyi_only":
                channels = ["yiyi"]
            elif channel_mode == "yiyi_first":
                channels = ["yiyi", "dwd"]
            else:
                channels = ["dwd", "yiyi"]

            file_done = False
            last_err = ""

            try:
                for ch in channels:
                    if stop_ev.is_set():
                        break

                    if ch == "dwd":
                        if not group_id:
                            last_err = "任务未绑定 DWD 群组"
                            continue
                        group = get_group(int(group_id))
                        if not group or not group.get("key_exists"):
                            last_err = "DWD 群组密钥不可用"
                            continue

                        tried_members = set()
                        while not stop_ev.is_set():
                            member = _pick_and_reserve_member(int(group_id), exclude_ids=tried_members)
                            if not member:
                                last_err = "DWD 群组当前无可用成员（已达配额或冷却中）"
                                break
                            tried_members.add(member["id"])
                            email = member["email"]
                            try:
                                _set_file_live(task_id, rel, {"channel": "DWD", "member": email, "size": size, "task_id": task_id, "task_name": tname, "speed": "启动中", "progress": "0%", "state": "uploading"})
                                _update_task_db(task_id, "running", f"[并发 {max_workers} · DWD {email}] 上传中: {os.path.basename(rel)}")

                                def _cb(sp: str, pc: str, _rel=rel):
                                    _set_file_live(task_id, _rel, {"speed": sp, "progress": pc})

                                # Pre-create remote parent folder under lock to prevent GD duplicate directories
                                remote_rel_full = f"{task['dst_path'].strip('/')}/{rel.strip('/')}".strip("/")
                                if "/" in remote_rel_full:
                                    parent_dir = remote_rel_full.rsplit("/", 1)[0]
                                    dir_key = f"{task['dst_drive_id']}:{parent_dir}"
                                    with _MKDIR_LOCK:
                                        now_m = time.monotonic()
                                        if now_m - _ENSURED_DIRS.get(dir_key, 0.0) > 600:
                                            ensure_remote_dir(group["key_path"], email, task["dst_drive_id"], parent_dir)
                                            _ENSURED_DIRS[dir_key] = now_m

                                code, msg = upload_file_dwd(
                                    local_file=full,
                                    rel_path=rel,
                                    file_size=size,
                                    key_path=group["key_path"],
                                    impersonate=email,
                                    drive_id=task["dst_drive_id"],
                                    dst_path=task["dst_path"],
                                    chunk_size=task.get("chunk_size") or "64M",
                                    bwlimit=task.get("bwlimit") or "",
                                    stop_event=stop_ev,
                                    progress_cb=_cb,
                                )
                                if code == "stopped":
                                    return
                                if code == "quota":
                                    mark_member_cooling(member["id"], float(group.get("cooldown_hours") or 24.0), msg)
                                    add_transfer_log(task_id, tname, rel, size, "dwd", email, "failed", False, "", msg)
                                    continue
                                if code != "ok":
                                    last_err = msg
                                    add_transfer_log(task_id, tname, rel, size, "dwd", email, "failed", False, "", msg)
                                    break

                                _set_file_live(task_id, rel, {"progress": "校验中", "state": "verifying"})
                                local_md5 = compute_md5(full) if mode == "move" else ""
                                remote_rel = f"{task['dst_path'].strip('/')}/{rel.strip('/')}".strip("/")
                                v_ok, md5_ok, v_msg = verify_remote_file(
                                    group["key_path"], email, task["dst_drive_id"], remote_rel, size, local_md5
                                )
                                if not v_ok:
                                    last_err = f"上传后核验失败: {v_msg}"
                                    add_transfer_log(task_id, tname, rel, size, "dwd", email, "failed", False, "", last_err)
                                    break

                                record_member_usage(member["id"], size)
                                if mode == "move":
                                    try:
                                        os.unlink(full)
                                        prune_empty_parents(full, local_path)
                                    except OSError as e:
                                        v_msg += f"（删除本地失败: {e}）"

                                scrape_eid = ""
                                if task.get("yiyi_scrape_enabled"):
                                    try:
                                        scrape_eid = enqueue_yiyi_scrape(
                                            task_id=task_id,
                                            group_id=int(group_id),
                                            dst_drive_id=task["dst_drive_id"],
                                            dst_drive_name=task.get("dst_drive_name") or "zero",
                                            dst_path=task["dst_path"],
                                            rel_path=rel,
                                            file_size=size,
                                            impersonate_email=email,
                                        )
                                    except Exception as e:
                                        v_msg += f"（刮削入队异常: {e}）"

                                add_transfer_log(task_id, tname, rel, size, "dwd", email, "ok", md5_ok, scrape_eid, v_msg)
                                _update_task_db(task_id, "running", f"[DWD · {email}] 已完成: {os.path.basename(rel)}", add_files=1, add_bytes=size)
                                with counters_lock:
                                    counters["ok"] += 1
                                    counters["done"] += 1
                                    _set_live(task_id, done_count=counters["done"])
                                file_done = True
                                break
                            finally:
                                _release_member(member["id"])

                    elif ch == "yiyi":
                        mount_path = task.get("yiyi_mount_path") or ""
                        if not _yiyi_channel_available(yiyi_status, mount_path):
                            last_err = "YiYi 上传池当前无可用账号或挂载目录不可用"
                            continue
                        _set_file_live(task_id, rel, {"channel": "YiYi", "member": "YiYi原生池", "size": size, "task_id": task_id, "task_name": tname, "speed": "启动中", "progress": "0%", "state": "uploading"})
                        _update_task_db(task_id, "running", f"[YiYi 原生] 交接中: {os.path.basename(rel)}")

                        def _cb_y(sp: str, pc: str, _rel=rel):
                            _set_file_live(task_id, _rel, {"speed": sp, "progress": pc})

                        code, msg = upload_file_yiyi(full, rel, size, mount_path, stop_ev, _cb_y)
                        if code == "stopped":
                            return
                        if code == "ok":
                            if mode == "move":
                                try:
                                    os.unlink(full)
                                    prune_empty_parents(full, local_path)
                                except OSError as e:
                                    msg += f"（删除本地失败: {e}）"
                            add_transfer_log(task_id, tname, rel, size, "yiyi", "YiYi原生池", "ok", False, "", msg)
                            _update_task_db(task_id, "running", f"[YiYi 原生] 已交接: {os.path.basename(rel)}", add_files=1, add_bytes=size)
                            with counters_lock:
                                counters["ok"] += 1
                                counters["done"] += 1
                                _set_live(task_id, done_count=counters["done"])
                            file_done = True
                            break
                        else:
                            last_err = msg
                            add_transfer_log(task_id, tname, rel, size, "yiyi", "YiYi原生池", "failed", False, "", msg)

                    if file_done:
                        break

                if not file_done and not stop_ev.is_set():
                    with counters_lock:
                        counters["fail"] += 1
                        counters["done"] += 1
                        _set_live(task_id, done_count=counters["done"])
                    _update_task_db(task_id, "running", f"跳过/失败: {os.path.basename(rel)} ({last_err[:100]})")
            finally:
                _set_file_live(task_id, rel, None)

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"gddwd-t{task_id}") as pool:
            futures = [pool.submit(_process_one, f) for f in files]
            for fut in futures:
                fut.result()

        if stop_ev.is_set():
            _update_task_db(task_id, "idle", f"已手动停止（本次已完成 {counters['ok']} 个）")
        else:
            summary = f"本轮完成：成功 {counters['ok']} 个" + (f"，失败/待重试 {counters['fail']} 个" if counters["fail"] else "")
            _update_task_db(task_id, "idle", summary)
    except Exception as e:
        _update_task_db(task_id, "error", f"执行异常: {e}")
    finally:
        with _STATE_LOCK:
            _ACTIVE_TASKS.pop(task_id, None)
            _STOP_EVENTS.pop(task_id, None)


def start_task(task_id: int) -> tuple:
    """Returns (started: bool, reason: str)."""
    limit = get_max_concurrent_tasks()
    with _STATE_LOCK:
        if task_id in _ACTIVE_TASKS:
            return False, "任务已在运行中"
        if len(_ACTIVE_TASKS) >= limit:
            return False, f"已达同时上传任务上限 ({len(_ACTIVE_TASKS)}/{limit})，请等待空闲或调高上限"
        _STOP_EVENTS[task_id] = threading.Event()
        _ACTIVE_TASKS[task_id] = {"task_id": task_id, "state": "starting", "active_files": {}}
    t = threading.Thread(target=_run_task_worker, args=(task_id,), name=f"gddwd-task-{task_id}", daemon=True)
    t.start()
    return True, "ok"


def stop_task(task_id: int) -> bool:
    with _STATE_LOCK:
        ev = _STOP_EVENTS.get(task_id)
        if not ev:
            return False
        ev.set()
        return True


def _watcher_loop() -> None:
    while not _WATCHER_STOP.is_set():
        try:
            now = time.monotonic()
            limit = get_max_concurrent_tasks()
            for task in list_tasks():
                tid = task["id"]
                if not task.get("enabled") or not task.get("watch_enabled"):
                    continue
                if is_task_running(tid):
                    continue
                with _STATE_LOCK:
                    if len(_ACTIVE_TASKS) >= limit:
                        break
                interval = max(15, int(task.get("watch_interval") or 60))
                if now - _LAST_SCAN.get(tid, 0.0) >= interval:
                    _LAST_SCAN[tid] = now
                    start_task(tid)
        except Exception:
            pass
        _WATCHER_STOP.wait(10.0)


def start_background_watcher() -> None:
    global _WATCHER_THREAD
    _WATCHER_STOP.clear()
    if _WATCHER_THREAD and _WATCHER_THREAD.is_alive():
        return
    _WATCHER_THREAD = threading.Thread(target=_watcher_loop, name="gddwd-watcher", daemon=True)
    _WATCHER_THREAD.start()


def stop_background_watcher() -> None:
    _WATCHER_STOP.set()
    with _STATE_LOCK:
        for ev in _STOP_EVENTS.values():
            ev.set()
