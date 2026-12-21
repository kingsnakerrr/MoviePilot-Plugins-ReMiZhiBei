"""独立的 MoviePilot V2 电视剧发现、推荐与下载插件。"""

import html
import json
import random
import secrets
import shutil
import threading
import time
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlencode
from typing import Any, Dict, List, Optional, Tuple

import requests

from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Body

from app.chain.download import DownloadChain
from app.chain.mediaserver import MediaServerChain
from app.chain.search import SearchChain
from app.chain.subscribe import SubscribeChain
from app.db.subscribe_oper import SubscribeOper
from app.core.context import MediaInfo
from app.core.module import ModuleManager
from app.core.config import settings
from app.db.site_oper import SiteOper
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.db.transferhistory_oper import TransferHistoryOper
from app.log import logger
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.plugins import _PluginBase
from app.scheduler import Scheduler
from app.schemas.types import MediaType, SystemConfigKey
from .history_rules import legacy_submission
from .catalog_rules import anime_seasons
from .catalog_store import CatalogStore
from .library_guard import inventory, emby_get
from .season_rules import (completed_seasons, has_chinese_subtitle_signal, next_missing_season,
                           normalize_present_episodes, release_year_matches, telegram_poster_url,
                           torrent_episode_coverage, torrent_title_matches_season, aired_seasons,
                           safe_torrent_coverage)
from .pt_coordinator import PTCoordinator, PTCoordinatorError


class PTBackoff(Exception):
    """Stop the scan when a PT request fails; never retry every search result."""


class SmartTVPush(_PluginBase):
    plugin_name = "智能下载电视剧资源_惹咪之北"
    plugin_desc = "电视剧与日韩欧美动漫推荐、单集补缺和入库查重。"
    plugin_icon = "Telegram_A.png"
    plugin_version = "0.3.15"
    plugin_author = "kingsnakerrr"
    author_url = "https://github.com/kingsnakerrr"
    plugin_config_prefix = "smarttvpush_"
    plugin_order = 61
    auth_level = 1

    _lanes = ("random", "annual", "anime")
    _lock = threading.RLock()
    _history_lock = threading.Lock()
    _tg_poll_lock = threading.Lock()
    _catalog_lock = threading.Lock()
    _disk_task_lock = threading.Lock()
    _anilist_lock = threading.Lock()
    _inventory_lock = threading.Lock()
    _subscribe_lock = threading.Lock()
    _missing_scan_lock = threading.Lock()
    _inventory_retry_at = 0
    _inventory_error = ''

    @staticmethod
    def _emby_configs():
        module = ModuleManager().get_running_module('EmbyModule')
        return [conf.config for conf in (module.get_configs() if module else {}).values()
                if getattr(conf, 'enabled', False) and getattr(conf, 'type', '') == 'emby']

    def _live_existing(self, media):
        return SimpleNamespace(seasons=inventory(self._emby_configs(), str(media.tmdb_id),
                                                 media.title, getattr(media, 'year', '')))

    def _download_plan(self, tmdb, media, season=None):
        detail = tmdb.get_info(mtype=MediaType.TV, tmdbid=int(media.tmdb_id)) or {}
        if not detail:
            raise ValueError('TMDB 详情读取失败')
        cache = {}
        def fetch(number):
            if number not in cache:
                cache[number] = tmdb.get_tv_season_detail(int(media.tmdb_id), number)
            if not cache[number]:
                raise ValueError('TMDB 季详情读取失败')
            return cache[number]
        complete = completed_seasons(detail, fetch)
        expected = aired_seasons(detail, fetch)
        existing = self._live_existing(media)
        missing = self._missing_seasons(expected, existing)
        selected = next_missing_season(expected, missing)
        if season is not None and selected != season:
            raise ValueError('本季已入库，或请先补齐前季；未提交下载')
        if selected is None:
            return {}, False
        present = existing.seasons.get(selected, set())
        # Partial seasons and airing seasons NEVER take a season pack.
        return {selected: missing[selected]}, bool(present) or selected not in complete

    @staticmethod
    def _pack_keys(tmdb_id, pack):
        return [f'{tmdb_id}:S{int(s):02d}E{int(e):03d}'
                for s, episodes in (pack.get('episode_numbers') or {}).items() for e in episodes]

    def _mark_submitted(self, submitted, tmdb_id, pack, download_id):
        for key in self._pack_keys(tmdb_id, pack):
            submitted[key] = {'time': time.time(), 'download_id': str(download_id)}
        self.save_data('submitted', submitted)

    def _submission_guard(self, media, pack):
        if not self.get_state() or not self._disk_status()['allowed']:
            raise ValueError('插件已关闭或磁盘保护中')
        if str(media.tmdb_id) in self._active_tmdb_ids():
            raise ValueError('本剧已在下载，未重复提交')
        submitted = self.get_data('submitted') or {}
        if any(key in submitted for key in self._pack_keys(media.tmdb_id, pack)):
            raise ValueError('这些集已提交，未重复下载')
        present = self._live_existing(media).seasons
        for s, episodes in (pack.get('episode_numbers') or {}).items():
            found = set(present.get(int(s), []))
            if found & set(episodes):
                raise ValueError('搜索期间部分集数已入库，取消旧资源；下轮只补缺集')
            if found and not pack.get('single_only'):
                raise ValueError('本季已有集数，禁止整季重复下载')

    def _refresh_catalog_inventory(self):
        try:
            store = self._catalog_store()
            if not store.inventory_due():
                return
            module = ModuleManager().get_running_module('EmbyModule')
            servers = list((module.get_instances() if module else {}).values())
            if not servers or not all(server.get_user() for server in servers):
                raise RuntimeError('Emby 未配置或连接失败，保留原入库状态')
            self._inventory_error = ''
            cutoff = time.time() - 900
            # Bounded batches: never load all cards or start one worker per card.
            for _ in range(20):
                rows = store.inventory_due(cutoff)
                if not rows:
                    break
                for row in rows:
                    seasons = {}
                    found = inventory(self._emby_configs(), row['tmdb_id'], row.get('title'),
                                      str(row.get('first_air_date') or '')[:4])
                    seasons = {str(number): sorted(episodes) for number, episodes in found.items()}
                    store.save_inventory(row['tmdb_id'], seasons)
                    time.sleep(0.15)
        except Exception as err:
            self._inventory_retry_at = time.time() + 300
            self._inventory_error = 'Emby 入库核对失败，5 分钟后重试；未覆盖已有状态。'
            logger.warning(f'SmartTVPush 入库状态核对失败：{err}')
        finally:
            self._inventory_lock.release()
    _pt_min_interval = 30
    _pt_cooldown_seconds = 3600

    def init_plugin(self, config: dict = None):
        self._config = self._normalize(config or {})
        self._backfill_download_history()
        self._history_sync_at = 0

    @classmethod
    def _normalize(cls, raw: dict) -> dict:
        site_ids = []
        raw_site_ids = raw.get("site_ids") or []
        if isinstance(raw_site_ids, str):
            raw_site_ids = raw_site_ids.replace("，", ",").split(",")
        for value in raw_site_ids:
            try:
                site_id = int(value)
            except (TypeError, ValueError):
                continue
            if site_id > 0 and site_id not in site_ids:
                site_ids.append(site_id)
        result = {"enabled": bool(raw.get("enabled", False)),
                  "disk_guard_enabled": bool(raw.get("disk_guard_enabled", True)),
                  "disk_guard_path": str(raw.get("disk_guard_path") or "/home"),
                  "disk_stop_gb": max(1, int(raw.get("disk_stop_gb") or 300)),
                  "disk_resume_gb": max(2, int(raw.get("disk_resume_gb") or 500)),
                  "site_ids": site_ids,
                  "anilist_username": str(raw.get("anilist_username") or "").strip(),
                  "anilist_access_token": str(raw.get("anilist_access_token") or "").strip(),
                  "telegram_bot_token": str(raw.get("telegram_bot_token") or "").strip(),
                  "telegram_admin_id": str(raw.get("telegram_admin_id") or "").strip(),
                  "telegram_channel_id": str(raw.get("telegram_channel_id") or "").strip()}
        for lane in cls._lanes:
            item = raw.get(lane) if isinstance(raw.get(lane), dict) else {}
            result[lane] = {
                "enabled": bool(item.get("enabled", False)),
                "mode": "auto" if item.get("mode") == "auto" else "manual",
                "interval_minutes": max(5, min(int(item.get("interval_minutes") or 30), 1440)),
                "batch_size": max(1, min(int(item.get("batch_size") or 5), 20)),
                "max_active_downloads": max(1, min(int(item.get("max_active_downloads") or 5), 30)),
                "year": max(1950, min(int(item.get("year") or datetime.now().year), datetime.now().year + 1)),
            }
        return result

    def get_state(self) -> bool:
        return bool(self._config.get("enabled"))

    def disk_guard_tick(self):
        """Tag proven plugin tasks, pause unfinished TV downloads on low disk, and auto-resume on recovery."""
        if not self.get_state() or not self._config.get("disk_guard_enabled"):
            return
        if not self._disk_task_lock.acquire(blocking=False):
            return
        try:
            owned = {str(row.get("download_id") or "").lower()
                     for row in self._load_download_history() if row.get("download_id")}
            disk = self._disk_status()
            blocked = not disk["allowed"]
            chain = DownloadChain()
            waiting = set(self.get_data("disk_guard_waiting") or [])
            waiting_changed = False
            torrents = chain.list_torrents(include_all_tags=True) or []
            current_by_hash = {}
            for torrent in torrents:
                task_hash = str(getattr(torrent, "hash", "") or "")
                tags = {s.strip() for s in str(getattr(torrent, "tags", "") or "").split(",") if s.strip()}
                if not task_hash or not (task_hash.lower() in owned or "智能下载电视剧" in tags):
                    continue
                current_by_hash[task_hash] = (torrent, tags)
                downloader = getattr(torrent, "downloader", None)
                if "智能下载电视剧" not in tags:
                    chain.set_torrents_tag(hashs=[task_hash], tags=["智能下载电视剧"], downloader=downloader)
                # 只暂停/恢复未下载完成的本插件种子，不动已完成/已整理做种的种子。
                try:
                    prog = float(getattr(torrent, "progress", 0) or 0)
                except (TypeError, ValueError):
                    prog = 0.0
                if "已整理" in tags or prog >= 99.99:
                    if task_hash in waiting:
                        waiting.discard(task_hash)
                        waiting_changed = True
                    continue
                state = str(getattr(torrent, "state", "") or "").lower()
                if blocked:
                    if task_hash not in waiting:
                        waiting.add(task_hash)
                        waiting_changed = True
                    if not state.startswith(("paused", "stopped")):
                        if chain.stop_torrents(hashs=[task_hash], downloader=downloader):
                            self._log("设置", f"硬盘保护已暂停：{getattr(torrent, 'title', task_hash)}")
                        else:
                            logger.error(f"电视剧硬盘保护暂停失败：{task_hash}")
            if not blocked and waiting:
                resumed = 0
                remaining = set()
                for task_hash in list(waiting):
                    entry = current_by_hash.get(task_hash)
                    if not entry:
                        continue
                    torrent, _ = entry
                    if chain.start_torrents(hashs=[task_hash], downloader=getattr(torrent, "downloader", None)):
                        resumed += 1
                    else:
                        remaining.add(task_hash)
                waiting = remaining
                waiting_changed = True
                if resumed:
                    self._log("设置", f"硬盘空间恢复至 {disk.get('free_gb')}G，已自动恢复 {resumed} 个暂停的电视剧种子")
            if waiting_changed:
                self.save_data("disk_guard_waiting", sorted(waiting))
        except Exception as err:
            logger.error(f"电视剧硬盘保护检查失败：{err}")
        finally:
            self._disk_task_lock.release()

    def _disk_status(self) -> dict:
        try:
            free = shutil.disk_usage(self._config["disk_guard_path"]).free / 1024 ** 3
        except OSError as err:
            return {"allowed": False, "free_gb": None, "message": f"磁盘检查失败：{err}"}
        stop = self._config["disk_stop_gb"]
        resume = max(stop + 1, self._config["disk_resume_gb"])
        paused = getattr(self, "_disk_paused", False)
        paused = free < (resume if paused else stop)
        self._disk_paused = paused
        return {"allowed": not self._config["disk_guard_enabled"] or not paused,
                "free_gb": round(free, 1), "paused": paused,
                "message": f"剩余 {free:.1f}G；低于 {stop}G 暂停，恢复到 {resume}G 后继续"}

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        return "vue", "dist/assets"

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return ([{"component": "VForm", "content": [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用电视剧插件（新安装默认关闭）"}}
        ]}], self._normalize({}))

    def get_page(self) -> Optional[List[dict]]:
        return None

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/status", "endpoint": self._api_status, "methods": ["POST"], "auth": "bear"},
            {"path": "/missing/page", "endpoint": self._api_missing_page, "methods": ["POST"], "auth": "bear"},
            {"path": "/missing/scan", "endpoint": self._api_missing_scan, "methods": ["POST"], "auth": "bear"},
            {"path": "/save", "endpoint": self._api_save, "methods": ["POST"], "auth": "bear"},
            {"path": "/run", "endpoint": self._api_run, "methods": ["POST"], "auth": "bear"},
            {"path": "/download", "endpoint": self._api_download, "methods": ["POST"], "auth": "bear"},
            {"path": "/candidate/remove", "endpoint": self._api_remove_candidate, "methods": ["POST"], "auth": "bear"},
            {"path": "/catalog/refresh", "endpoint": self._api_catalog_refresh, "methods": ["POST"], "auth": "bear"},
            {"path": "/catalog/page", "endpoint": self._api_catalog_page, "methods": ["POST"], "auth": "bear"},
            {"path": "/catalog/download", "endpoint": self._api_catalog_download, "methods": ["POST"], "auth": "bear"},
            {"path": "/catalog/subscribe", "endpoint": self._api_catalog_subscribe, "methods": ["POST"], "auth": "bear"},
            {"path": "/telegram/check", "endpoint": self._api_telegram_check, "methods": ["POST"], "auth": "bear"},
            {"path": "/anilist/check", "endpoint": self._api_anilist_check, "methods": ["POST"], "auth": "bear"},
            {"path": "/update/check", "endpoint": self._api_update_check, "methods": ["POST"], "auth": "bear"},
            {"path": "/update/apply", "endpoint": self._api_update_apply, "methods": ["POST"], "auth": "bear"},
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        return [
            {"id": "SmartTVPushDiskGuard", "name": "电视剧下载磁盘保护与来源标签",
             "trigger": IntervalTrigger(seconds=30), "func": self.disk_guard_tick},
            {"id": "SmartTVPushTick", "name": "电视剧推荐到期换批与定时推送",
             "trigger": IntervalTrigger(minutes=1), "func": self.scheduled_run},
            {"id": "SmartTVPushTelegram", "name": "电视剧专属 Telegram 按钮监听",
             "trigger": IntervalTrigger(seconds=10), "func": self._poll_telegram},
        ]

    def stop_service(self):
        pass

    def _api_status(self, payload: dict = Body(default={})) -> dict:
        # Never do downloader/database I/O in the page's polling request. A scan
        # can hold _lock for minutes, so status must remain a read-only snapshot.
        state = self.get_data("state") or {}
        return {"success": True, "version": self.plugin_version,
                "config": self._public_config(), "state": state, "disk_status": self._disk_status(),
                "download_history": list(reversed([row for row in self._load_download_history()
                                                   if row.get("emby_imported_at")])),
                "active_downloads": self.get_data("active_downloads") or [],
                "anime_catalog": [],
                "catalog_updated_at": self.get_data("anime_catalog_updated_at") or "",
                "catalog_refreshing": self._catalog_lock.locked(),
                "catalog_actions": self.get_data("catalog_actions") or {},
                "pt_usage": self._pt_usage_summary(),
                "site_options": self._site_options(),
                "logs": (self.get_data("logs") or [])[-500:][::-1]}

    @staticmethod
    def _site_options() -> List[dict]:
        """与电影插件一致，从 MoviePilot 当前配置读取站点名和 ID。"""
        try:
            options = []
            for site in SiteOper().list_order_by_pri() or []:
                site_id = getattr(site, "id", None)
                if not site_id or bool(getattr(site, "public", 0)) or not getattr(site, "is_active", True):
                    continue
                name = str(getattr(site, "name", "") or getattr(site, "domain", "") or f"站点 {site_id}")
                domain = str(getattr(site, "domain", "") or "")
                options.append({"title": f"{name} · {domain}" if domain and domain not in name else name,
                                "value": int(site_id)})
            return options
        except Exception as err:
            logger.warning(f"SmartTVPush 读取 MoviePilot 站点列表失败：{err}")
            return []

    def _public_config(self) -> dict:
        return {**self._config, "telegram_bot_token": "", "anilist_access_token": "",
                "anilist_token_set": bool(self._config.get("anilist_access_token")),
                "telegram_token_set": bool(self._config.get("telegram_bot_token"))}

    def _api_anilist_check(self, payload: dict = Body(default={})) -> dict:
        headers = {"Accept": "application/json"}
        token = self._config.get("anilist_access_token")
        username = self._config.get("anilist_username")
        variables = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
            query = "{ Viewer { id name } }"
        elif username:
            query = "query($name:String){ User(name:$name){ id name } }"
            variables = {"name": username}
        else:
            query = "{ Page(perPage:1){ media(type:ANIME){ id } } }"
        try:
            response = requests.post("https://graphql.anilist.co", json={"query": query, "variables": variables},
                                     headers=headers, timeout=(5, 15))
            if response.status_code != 200:
                return {"success": False, "message": f"AniList 返回 HTTP {response.status_code}，请稍后再试或检查 Token"}
            data = response.json()
            if data.get("errors"):
                return {"success": False, "message": "AniList 查询失败，请检查用户名或 Token 是否有效"}
            account = data.get("data", {}).get("Viewer") or data.get("data", {}).get("User")
            return {"success": True, "message": f"AniList 连接正常：{account['name']}" if account else "AniList 公开 API 连接正常，无需密钥"}
        except (requests.RequestException, ValueError):
            return {"success": False, "message": "AniList 连接失败或超时，请检查网络"}

    def _api_save(self, payload: dict = Body(default={})) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"success": False, "message": "本轮扫描尚未结束，请稍后保存；避免清空刚发出的待确认推荐"}
        try:
            return self._save_config(payload)
        finally:
            self._lock.release()

    def _save_config(self, payload: dict) -> dict:
        raw = (payload or {}).get("config") or {}
        config = self._normalize(raw)
        if not config["anilist_access_token"] and not raw.get("anilist_clear_token"):
            config["anilist_access_token"] = self._config.get("anilist_access_token", "")
        valid_site_ids = {row["value"] for row in self._site_options()}
        if valid_site_ids and any(site_id not in valid_site_ids for site_id in config["site_ids"]):
            return {"success": False, "message": "所选站点已从 MoviePilot 删除，请刷新页面后重新勾选"}
        if not config["telegram_bot_token"] and not raw.get("telegram_clear_token"):
            config["telegram_bot_token"] = self._config.get("telegram_bot_token", "")
        if config["telegram_admin_id"] and not config["telegram_admin_id"].isdigit():
            return {"success": False, "message": "管理员必须填写 Telegram 数字用户 ID"}
        # 与 MoviePilot 自身机器人共用 Token 会抢占 getUpdates，按钮可能被另一方吞掉。
        for notification in self.systemconfig.get(SystemConfigKey.Notifications) or []:
            existing = str((notification.get("config") or {}).get("TELEGRAM_TOKEN") or "") if isinstance(notification, dict) else ""
            if config["telegram_bot_token"] and existing == config["telegram_bot_token"]:
                return {"success": False, "message": "请使用电视剧插件专属机器人 Token，不能与 MoviePilot 自身机器人共用"}
        telegram_changed = any(config.get(field) != self._config.get(field) for field in
                               ("telegram_bot_token", "telegram_admin_id", "telegram_channel_id"))
        if not config["enabled"] or telegram_changed:
            state = self.get_data("state") or {}
            for lane in self._lanes:
                if state.get(lane):
                    self._expire_batch(lane, state[lane])
            self.save_data("state", state)
        if config["telegram_bot_token"] != self._config.get("telegram_bot_token"):
            self.save_data("telegram_offset", 0)
        self._config = config
        self.update_config(config)
        Scheduler().update_plugin_job(self.__class__.__name__)
        self._log("设置", "已保存配置并更新定时服务；Telegram 专属机器人设置由三个分类共用")
        return {"success": True, "config": self._public_config()}

    def _api_run(self, payload: dict = Body(default={})) -> dict:
        lane = str((payload or {}).get("lane") or "")
        if lane not in self._lanes:
            return {"success": False, "message": "未知分类"}
        if not self.get_state():
            return {"success": False, "message": "请先启用插件"}
        if not self._disk_status()["allowed"]:
            return {"success": False, "message": "磁盘空间保护已暂停扫描，请先清理空间"}
        threading.Thread(target=self._run_lane, args=(lane, True), daemon=True).start()
        return {"success": True, "message": "已开始扫描，稍后刷新查看结果"}

    def _api_download(self, payload: dict = Body(default={})) -> dict:
        lane = str((payload or {}).get("lane") or "")
        key = str((payload or {}).get("key") or "")
        try:
            pack_index = int((payload or {}).get("pack_index"))
        except (TypeError, ValueError):
            return {"success": False, "message": "请选择季度资源"}
        if lane not in self._lanes or not 0 <= pack_index < 20:
            return {"success": False, "message": "无效的分类或季度"}
        return self._confirm_download(lane, key, pack_index)

    def _api_remove_candidate(self, payload: dict = Body(default={})) -> dict:
        lane = str((payload or {}).get("lane") or "")
        key = str((payload or {}).get("key") or "")
        if lane not in self._lanes or not key:
            return {"success": False, "message": "无效候选"}
        if not self._lock.acquire(blocking=False):
            return {"success": False, "message": "扫描正在运行，请稍后重试"}
        try:
            state = self.get_data("state") or {}
            item = state.get(lane) or {}
            candidates = item.get("candidates") or []
            item["candidates"] = [row for row in candidates if row.get("key") != key]
            pending = (item.get("pending") or {}).pop(key, None)
            if pending:
                self._delete_message(pending)
            self._save_lane_state(lane, item)
            return {"success": True, "message": "已从本轮候选列表移除"}
        finally:
            self._lock.release()

    def _ensure_anime_catalog(self, force: bool = False) -> bool:
        """Refresh TMDB-only cards in the background; merely browsing never searches PT."""
        checked = float(self.get_data("anime_catalog_checked_at") or 0)
        if time.time() - checked < (60 if force else 600):
            return False
        if not self._catalog_lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._refresh_anime_catalog, daemon=True).start()
        return True

    def _catalog_store(self, source='tmdb'):
        store = CatalogStore(self.get_data_path() / f'{source}_catalog.sqlite')
        if source == 'tmdb' and not self.get_data('catalog_sqlite_migrated'):
            store.upsert(self.get_data('anime_catalog') or [])
            self.save_data('catalog_sqlite_migrated', True)
        return store

    def _api_catalog_page(self, payload: dict = Body(default={})) -> dict:
        source = str(payload.get('source') or 'tmdb')
        page = max(1, min(int(payload.get('page') or 1), 100000 if source == 'tmdb' else 100))
        category = str(payload.get('category') or 'all')
        search = str(payload.get('search') or '')[:150].strip()
        if source == 'tmdb':
            if time.time() >= self._inventory_retry_at and self._inventory_lock.acquire(False):
                threading.Thread(target=self._refresh_catalog_inventory, daemon=True).start()
            return {'success': True, **self._catalog_store().page(page, category, search),
                    'inventory_refreshing': self._inventory_lock.locked(),
                    'inventory_error': self._inventory_error,
                    'sync': self.get_data('anime_catalog_sync') or {},
                    'updated_at': self.get_data('anime_catalog_updated_at') or '',
                    'next_page': self.get_data('anime_catalog_next_page') or 1}
        if source != 'anilist':
            return {'success': False, 'message': '未知资料源'}
        store = self._catalog_store('anilist')
        key = json.dumps([2, page, category, search])
        cached = store.cached(key)
        if cached:
            return {'success': True, **cached, 'cached': True}
        if not self._anilist_lock.acquire(False):
            return {'success': False, 'message': 'AniList 正在查询，请稍后再试'}
        try:
            if time.time() < getattr(self, '_anilist_next_request', 0):
                return {'success': False, 'message': 'AniList 请求间隔或限流冷却中，请稍后再试'}
            self._anilist_next_request = time.time() + 3
            variables = {'page': page, 'search': search or None,
                         'status': {'airing': 'RELEASING', 'ended': 'FINISHED'}.get(category),
                         'genre': {'action':'Action','fantasy':'Fantasy','comedy':'Comedy'}.get(category),
                         'score': 80 if category == 'high' else None}
            # AniList rejects comparison operators with explicit null values.
            variables = {key: value for key, value in variables.items() if value is not None}
            query = '''query($page:Int,$search:String,$status:MediaStatus,$genre:String,$score:Int){
              Page(page:$page,perPage:50){ pageInfo{hasNextPage currentPage}
                media(type:ANIME,countryOfOrigin:"JP",isAdult:false,format_in:[TV,TV_SHORT,ONA,OVA],
                  search:$search,status:$status,genre:$genre,averageScore_greater:$score,sort:POPULARITY_DESC){
                  id title{native romaji english} coverImage{large} averageScore genres status format
                  episodes seasonYear siteUrl nextAiringEpisode{episode airingAt}
                }
              }}'''
            response = requests.post('https://graphql.anilist.co', json={'query':query,'variables':variables}, timeout=(5,20))
            if response.status_code == 429:
                self._anilist_next_request = time.time() + 60
            if response.status_code != 200:
                return {'success': False, 'message': f'AniList HTTP {response.status_code}，旧卡片未删除'}
            result = response.json()
            if result.get('errors'):
                return {'success': False, 'message': 'AniList 查询失败，请稍后重试'}
            data = result['data']['Page']
            result = {'items':data['media'], 'page':page, 'has_next':data['pageInfo']['hasNextPage'],
                      'updated_at':datetime.now().strftime('%Y-%m-%d %H:%M')}
            store.cache(key, result)
            return {'success': True, **result, 'cached':False}
        except (requests.RequestException, ValueError, KeyError):
            return {'success': False, 'message': 'AniList 网络连接失败，旧卡片未删除'}
        finally:
            self._anilist_lock.release()

    def _api_missing_page(self, payload: dict = Body(default={})):
        category = 'missing_anime' if payload.get('kind') == 'anime' else 'missing_tv'
        return {'success': True, **self._catalog_store('missing').page(
            max(1, int(payload.get('page') or 1)), category, str(payload.get('search') or '')[:150]),
            'scanning': self._missing_scan_lock.locked(),
            'scan': self.get_data('missing_scan') or {}}

    def _api_missing_scan(self, payload: dict = Body(default={})):
        if not self._missing_scan_lock.acquire(False):
            return {'success': False, 'message': '正在核对，请等待本批完成'}
        threading.Thread(target=self._scan_missing_batch, daemon=True).start()
        return {'success': True, 'message': '后台核对下一批 50 部库内剧集，不搜索 PT、不添加下载'}

    def _scan_missing_batch(self):
        state = self.get_data('missing_scan') or {'server': 0, 'offset': 0, 'checked': 0}
        try:
            configs = self._emby_configs()
            if not configs:
                raise ValueError('没有可用 Emby')
            server = int(state.get('server') or 0) % len(configs)
            offset = int(state.get('offset') or 0)
            batch = emby_get(configs[server], 'Items', Recursive='true', IncludeItemTypes='Series',
                             Fields='ProviderIds', StartIndex=offset, Limit=50, SortBy='SortName', SortOrder='Ascending')
            store = self._catalog_store('missing')
            tmdb = TmdbApi(language='zh-CN')
            errors = 0
            for show in batch['Items']:
                tmdb_id = str((show.get('ProviderIds') or {}).get('Tmdb') or '')
                if not tmdb_id.isdigit():
                    continue
                try:
                    detail = tmdb.get_info(mtype=MediaType.TV, tmdbid=int(tmdb_id)) or {}
                    if not detail:
                        raise ValueError('TMDB 返回空详情')
                    expected = aired_seasons(detail, lambda n: tmdb.get_tv_season_detail(int(tmdb_id), n))
                    present = inventory(configs, tmdb_id, detail.get('name'), str(detail.get('first_air_date') or '')[:4])
                    missing = self._missing_seasons(expected, SimpleNamespace(seasons=present))
                    if missing:
                        store.upsert([{'tmdb_id': tmdb_id, 'title': detail.get('name') or show['Name'],
                            'poster': 'https://image.tmdb.org/t/p/w342' + str(detail.get('poster_path') or ''),
                            'genre_ids': [g['id'] for g in detail.get('genres') or []],
                            'seasons': [{'number': s, 'label': f'S{s:02d}', 'episodes': max(expected[s]),
                                         'missing_numbers': sorted(eps)} for s, eps in missing.items()]}])
                        store.save_inventory(tmdb_id, {str(s): sorted(eps) for s, eps in present.items()})
                    else:
                        store.remove(tmdb_id)
                except Exception as err:
                    errors += 1
                    logger.warning(f'SmartTVPush 缺集核验 {tmdb_id}: {type(err).__name__}')
                time.sleep(0.2)
            state['checked'] = int(state.get('checked') or 0) + len(batch['Items'])
            state['offset'] = offset + len(batch['Items'])
            if state['offset'] >= int(batch.get('TotalRecordCount') or 0):
                state['offset'] = 0
                state['server'] = server + 1
                state['complete'] = state['server'] >= len(configs)
                if state['complete']:
                    state['server'] = 0
            else:
                state['complete'] = False
            state['message'] = f'本批核对 {len(batch["Items"])} 部，{errors} 部无法核验；失败项未标为未入库'
        except Exception as err:
            state['message'] = '扫描失败：' + type(err).__name__
        finally:
            state['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            self.save_data('missing_scan', state)
            self._missing_scan_lock.release()

    def _api_catalog_refresh(self, payload: dict = Body(default={})) -> dict:
        started = self._ensure_anime_catalog(force=True)
        return {"success": True, "message": "正在后台同步 TMDB 动漫目录" if started else "动漫目录正在同步中"}

    def _refresh_anime_catalog(self):
        try:
            # A failed TMDB refresh must not be retried by every 30-second status poll.
            self.save_data("anime_catalog_checked_at", time.time())
            tmdb = TmdbApi(language="zh-CN")
            params = {"sort_by": "popularity.desc", "with_genres": "16",
                      "with_origin_country": "JP|KR|US|CA|GB|FR|DE|ES|IT|BE|IE|SE|NO|DK|FI|NL|AT|CH|PL|PT|CZ|HU|GR|RO|UA",
                      "include_adult": "false", "page": 1}
            discovered = []
            seen = set()
            first_page = max(1, min(int(self.get_data("anime_catalog_next_page") or 1), 500))
            if not self.get_data('catalog_regions_v2'):
                first_page = 1
                self.save_data('catalog_regions_v2', True)
            if not self.get_data('catalog_all_votes'):
                first_page = 1
                self.save_data('catalog_all_votes', True)
            last_page = first_page
            source_total = 0
            source_pages = 0
            for offset in range(10):
                time.sleep(0.3)
                page = first_page + offset
                if page > 500:
                    break
                params["page"] = page
                response = tmdb.discover._request_obj('/discover/tv', urlencode(params), call_cached=False)
                if not isinstance(response, dict) or 'results' not in response:
                    raise ValueError('TMDB 目录请求失败，保留扫描位置')
                source_total = int(response.get('total_results') or 0)
                source_pages = int(response.get('total_pages') or 0)
                last_page = page
                for info in response['results']:
                    if not self._is_japanese_anime(info) or info.get("id") in seen:
                        continue
                    discovered.append(info)
                    seen.add(info["id"])
                if page >= source_pages:
                    break
            store = self._catalog_store()
            fresh = store.fresh_ids()
            cards = {}
            refresh_rows = [row for row in discovered[:200] if str(row['id']) not in fresh]
            refresh_rows += [row for row in store.due() if row['id'] not in seen]
            failures = 0
            for info in refresh_rows:
                if failures >= 3:
                    break
                time.sleep(0.3)
                tmdb_id = str(info["id"])
                try:
                    detail = tmdb.get_info(mtype=MediaType.TV, tmdbid=int(tmdb_id)) or {}
                    if not detail:
                        # TMDB 返回 404/空详情的失效条目直接清理，避免反复卡住目录同步游标。
                        store.remove(tmdb_id)
                        logger.info(f"SmartTVPush TMDB 动漫卡片 {tmdb_id} 已失效（404），已从待刷新队列移除")
                        continue
                    poster_path = str(detail.get("poster_path") or info.get("poster_path") or "")
                    poster = (f"https://image.tmdb.org/t/p/w500{poster_path}"
                              if poster_path.startswith("/") else poster_path)
                    cards[tmdb_id] = {"tmdb_id": tmdb_id,
                                  "title": detail.get("name") or info.get("name") or "",
                                  "original_title": detail.get("original_name") or "",
                                  "poster": poster,
                                  "rating": detail.get("vote_average") or info.get("vote_average") or 0,
                                  "vote_count": detail.get("vote_count") or info.get("vote_count") or 0,
                                  "genres": [str(g.get("name")) for g in detail.get("genres") or [] if g.get("name")],
                                  "genre_ids": detail.get("genre_ids") or info.get("genre_ids") or [],
                                  "first_air_date": detail.get("first_air_date") or info.get("first_air_date") or "",
                                  "status": detail.get("status") or "",
                                  "seasons": anime_seasons(detail)}
                except Exception as err:
                    failures += 1
                    logger.warning(f"SmartTVPush TMDB 动漫卡片 {tmdb_id} 同步失败：{type(err).__name__}: {err}")
                if len(cards) % 10 == 0 and cards:
                    store.upsert(cards.values())
            if cards or discovered:
                if cards:
                    store.upsert(cards.values())
                self.save_data("anime_catalog_next_page", first_page if failures else (1 if last_page >= min(source_pages,500) else last_page + 1))
                self.save_data('anime_catalog_sync', {'source_total': source_total, 'source_pages': source_pages,
                    'scanned_page': last_page, 'cycle_complete': not failures and last_page >= source_pages,
                    'updated_cards': len(cards), 'message': '详情失败，下轮重试本批' if failures else '本批同步成功'})
                self.save_data("anime_catalog_updated_at", datetime.now().strftime("%Y-%m-%d %H:%M"))
                self.save_data("anime_catalog_checked_at", time.time())
            else:
                self.save_data("anime_catalog_next_page", 1)
                logger.warning("SmartTVPush TMDB 动漫目录为空，保留旧缓存")
        except Exception as err:
            sync = self.get_data('anime_catalog_sync') or {}
            sync['message'] = '同步失败，保留原数据及扫描位置，下轮重试'
            self.save_data('anime_catalog_sync', sync)
            logger.warning(f"SmartTVPush TMDB 动漫目录同步失败：{type(err).__name__}: {err}")
        finally:
            self._catalog_lock.release()

    def _set_catalog_action(self, key: str, status: str, message: str):
        with self._lock:
            actions = self.get_data("catalog_actions") or {}
            actions[key] = {"status": status, "message": message,
                            "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
            self.save_data("catalog_actions", dict(list(actions.items())[-200:]))

    def _api_catalog_subscribe(self, payload: dict = Body(default={})) -> dict:
        # Compatibility for cached old pages: no subscription bypass of single-only rules.
        return self._api_catalog_download(payload)

    def _legacy_catalog_subscribe(self, payload: dict = Body(default={})) -> dict:
        # Manual endpoint only: automated lanes never call this route.
        try:
            tmdb_id, season = int(payload.get('tmdb_id')), int(payload.get('season'))
            if tmdb_id <= 0 or not 1 <= season < 99:
                raise ValueError()
        except (TypeError, ValueError):
            return {'success': False, 'message': '无效的动漫或季度'}
        if not self._disk_status()['allowed']:
            return {'success': False, 'message': '磁盘保护中，MP 订阅可能触发下载，请清理空间后再订阅'}
        if not self.get_state():
            return {'success': False, 'message': '请先启用插件'}
        if not self._subscribe_lock.acquire(False):
            return {'success': False, 'message': '正在提交订阅，请稍后再试'}
        key = self._season_key(str(tmdb_id), season)
        self._set_catalog_action(key, 'subscribing', '正在提交 MoviePilot 订阅')
        threading.Thread(target=self._catalog_subscribe_job, args=(tmdb_id, season, key), daemon=True).start()
        return {'success': True, 'message': f'正在提交 S{season:02d} 订阅，后续由 MP 按订阅规则追更'}

    def _catalog_subscribe_job(self, tmdb_id, season, key):
        try:
            if SubscribeOper().exists(tmdbid=tmdb_id, season=season):
                self._set_catalog_action(key, 'subscribed', '此季度已在 MoviePilot 订阅中')
                return
            detail = TmdbApi(language='zh-CN').get_info(mtype=MediaType.TV, tmdbid=tmdb_id) or {}
            genres = detail.get('genre_ids') or [g.get('id') for g in detail.get('genres', [])]
            if not self._is_japanese_anime({**detail, 'genre_ids': genres}):
                raise ValueError('此条目不是日本动画剧集')
            selected = next((s for s in anime_seasons(detail) if s['number'] == season), None)
            if not selected or selected['state'] != '更新中':
                raise ValueError('仅更新中的季度使用追更订阅，已播完请下载整季')
            sid, message = SubscribeChain().add(title=detail.get('name') or '',
                year=str(detail.get('first_air_date') or '')[:4], mtype=MediaType.TV,
                tmdbid=tmdb_id, season=season, exist_ok=True, username=settings.SUPERUSER)
            if not sid:
                raise ValueError(message or 'MoviePilot 未返回订阅 ID')
            self._set_catalog_action(key, 'subscribed', f'已加入 MoviePilot 订阅（ID：{sid}），由 MP 规则追更')
        except Exception as err:
            self._set_catalog_action(key, 'error', str(err))
            logger.warning(f'SmartTVPush 订阅失败 {key}: {err}')
        finally:
            self._subscribe_lock.release()

    def _api_catalog_download(self, payload: dict = Body(default={})) -> dict:
        lane = str(payload.get('lane') or 'anime')
        if lane not in ('anime', 'random'):
            return {'success': False, 'message': '无效分类'}
        if not self._disk_status()["allowed"]:
            return {"success": False, "message": "磁盘空间保护已暂停下载，请先清理空间"}
        if not self.get_state():
            return {"success": False, "message": "请先启用插件总开关"}
        try:
            tmdb_id = int((payload or {}).get("tmdb_id"))
            season = int((payload or {}).get("season"))
        except (TypeError, ValueError):
            return {"success": False, "message": "无效的动漫或季度"}
        if tmdb_id <= 0 or not 1 <= season <= 99:
            return {"success": False, "message": "无效的动漫或季度"}
        key = self._season_key(str(tmdb_id), season)
        actions = self.get_data("catalog_actions") or {}
        if (actions.get(key) or {}).get("status") == "searching":
            return {"success": False, "message": "这个季度正在查找资源，请稍候"}
        no_resource = self.get_data("catalog_no_resource") or {}
        if time.time() - float(no_resource.get(key) or 0) < 1800:
            return {"success": False, "message": "半小时内已查过且没有合格整季包，稍后再试"}
        self._set_catalog_action(key, "searching", "正在核验库存并搜索缺失资源")
        threading.Thread(target=self._catalog_download_job, args=(str(tmdb_id), season, key, lane), daemon=True).start()
        return {"success": True, "message": f"已开始查找 S{season:02d}，结果会显示在卡片上"}

    def _catalog_download_job(self, tmdb_id: str, season: int, key: str, lane: str = 'anime'):
        if not self._disk_status()["allowed"]:
            self._set_catalog_action(key, "error", "磁盘空间保护已暂停下载")
            return
        if not self._lock.acquire(blocking=False):
            self._set_catalog_action(key, "error", "正在执行另一轮扫描，请稍后再点")
            return
        try:
            tmdb = TmdbApi(language="zh-CN")
            detail = tmdb.get_info(mtype=MediaType.TV, tmdbid=int(tmdb_id)) or {}
            if lane == 'anime' and not self._is_japanese_anime(detail):
                raise ValueError("TMDB 未将此剧识别为支持地区的动画")
            if sum(row.get('lane') == lane for row in self._refresh_active_downloads()) >= self._config[lane]['max_active_downloads']:
                raise ValueError('本分类已达到同时下载上限')
            media = MediaInfo(tmdb_info=detail)
            expected, single_only = self._download_plan(tmdb, media, season)
            submitted = self.get_data("submitted") or {}
            if tmdb_id in self._active_tmdb_ids():
                raise ValueError("这个季度已有下载任务或正在下载，请勿重复提交")
            pt_site_ids = self._pt_site_ids()
            if not pt_site_ids:
                raise ValueError("没有已启用的私有 PT 站点")
            counts = {"search": 0, "token": 0}
            self._reserve_pt("search", counts)
            contexts = [ctx for ctx in self._search_contexts(media, pt_site_ids)
                        if getattr(ctx, "torrent_info", None) and getattr(ctx, "media_info", None)
                        and str(ctx.media_info.tmdb_id) == tmdb_id]
            strict_year = season == 1 and self._catalog_store().has_title_collision(tmdb_id, detail.get("name"))
            packs = self._select_packs(contexts, {season: expected[season]}, submitted, tmdb_id, counts,
                                       target_year=str(detail.get("first_air_date") or "")[:4],
                                       require_year=strict_year, single_only=single_only)
            if not packs:
                no_resource = self.get_data("catalog_no_resource") or {}
                no_resource[key] = time.time()
                self.save_data("catalog_no_resource", no_resource)
                self._set_catalog_action(key, "no_resource", "未找到合格的中文字幕单集种子，不会改下整季" if single_only else "未找到合格的完整季 PT 大包")
                return
            context, pack = packs[0]
            self._submission_guard(media, pack)
            download_id, error = DownloadChain().download_single(
                context=context, torrent_content=pack["content"],
                source=self.__class__.__name__, username=self.plugin_name,
                label="MOVIEPILOT,智能下载电视剧", return_detail=True)
            if not download_id:
                raise RuntimeError(error or "MoviePilot 拒绝下载任务")
            self._mark_submitted(submitted, tmdb_id, pack, download_id)
            self.save_data("submitted", submitted)
            self._record_download(lane, media, pack, "manual", str(download_id))
            self._set_catalog_action(key, "submitted", f"S{season:02d} 已提交给 MoviePilot 下载")
            self._log(lane, f"{media.title_year} {pack.get('episode_numbers')} 从目录提交下载，任务 {download_id}")
        except Exception as err:
            self._set_catalog_action(key, "error", f"{type(err).__name__}: {err}")
            self._log(lane, f"目录 S{season:02d} 提交失败：{type(err).__name__}: {err}")
        finally:
            self._lock.release()

    def _log(self, kind: str, message: str):
        with self._lock:
            rows = self.get_data("logs") or []
            rows.append({"time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                         "type": kind, "message": message})
            self.save_data("logs", rows[-500:])
        logger.info(f"SmartTVPush {kind}: {message}")

    def _load_download_history(self) -> list:
        rows = self.get_data("download_history")
        return rows if isinstance(rows, list) else []

    def _backfill_download_history(self):
        """One-time migration from successful plugin logs; older logs have no task ID."""
        if self.get_data("download_history_backfilled_v1"):
            return
        with self._lock:
            if self.get_data("download_history_backfilled_v1"):
                return
            rows = self._load_download_history()
            identities = {(row.get("lane"), row.get("title"), tuple(row.get("seasons") or []),
                           str(row.get("submitted_at") or "").replace("T", " ")[:16]) for row in rows}
            for log in self.get_data("logs") or []:
                item = legacy_submission(log)
                if not item:
                    continue
                identity = (item["lane"], item["title"], tuple(item["seasons"]),
                            item["submitted_at"].replace("T", " ")[:16])
                if identity not in identities:
                    rows.append(item)
                    identities.add(identity)
            rows.sort(key=lambda row: str(row.get("submitted_at") or ""))
            self.save_data("download_history", rows[-1000:])
            self.save_data("download_history_backfilled_v1", True)

    def _record_download(self, lane: str, media, pack: dict, mode: str, download_id: str):
        """Record accepted MoviePilot submissions per lane; this is not download completion."""
        try:
            with self._history_lock:
                rows = self._load_download_history()
                rows.append({"lane": lane, "tmdb_id": str(media.tmdb_id),
                             "title": media.title_year,
                             "seasons": [f"S{season:02d}" for season in pack["seasons"]],
                             "episode_numbers": pack.get("episode_numbers") or {},
                             "submitted_at": datetime.now().isoformat(timespec="seconds"),
                             "mode": mode, "download_id": str(download_id),
                             "site_name": pack.get("site_name") or "",
                             "seeders": pack.get("seeders"),
                             "poster": str(media.get_poster_image() or ""), "legacy": False})
                self.save_data("download_history", rows[-1000:])
        except Exception as err:
            logger.warning(f"SmartTVPush 下载已提交但记录写入失败：{type(err).__name__}")

    def _sync_download_history(self):
        """Enrich own MP submissions and show only downloader-completed tasks."""
        now = time.time()
        if now - getattr(self, "_history_sync_at", 0) < 300:
            return
        if not self._history_lock.acquire(blocking=False):
            return
        try:
            if now - getattr(self, "_history_sync_at", 0) < 300:
                return
            self._history_sync_at = now
        finally:
            self._history_lock.release()
        rows = self._load_download_history()
        pending = [row for row in rows if not row.get("emby_imported_at")]
        missing_metadata = [row for row in rows if not row.get("download_id") or not row.get("poster")]
        if not pending and not missing_metadata:
            return
        mp_records = []
        if missing_metadata:
            try:
                oper = DownloadHistoryOper()
                for page in range(1, 51):
                    batch = oper.list_by_page(page=page, count=200) or []
                    if not batch:
                        break
                    for record in batch:
                        note = getattr(record, "note", None)
                        if isinstance(note, str):
                            try:
                                note = json.loads(note)
                            except (TypeError, ValueError):
                                note = None
                        if isinstance(note, dict) and note.get("source") == self.__class__.__name__:
                            mp_records.append(record)
                    if len(batch) < 200:
                        break
            except Exception as err:
                logger.warning(f"SmartTVPush 读取 MoviePilot 下载历史失败：{type(err).__name__}: {err}")
        # Match legacy log rows by title, submitted minute and season. Never borrow another plugin's task.
        for row in missing_metadata:
            for record in mp_records:
                record_title = str(getattr(record, "title", "") or "")
                year = str(getattr(record, "year", "") or "")
                display_title = f"{record_title} ({year})" if year and year not in record_title else record_title
                record_seasons = [season.strip() for season in str(getattr(record, "seasons", "") or "").split(",") if season.strip()]
                same_hash = row.get("download_id") and str(row["download_id"]).lower() == str(getattr(record, "download_hash", "") or "").lower()
                same_legacy = (row.get("legacy") and row.get("title") == display_title
                               and row.get("seasons") == record_seasons
                               and str(row.get("submitted_at") or "")[:16] == str(getattr(record, "date", "") or "")[:16])
                if not (same_hash or same_legacy):
                    continue
                row["download_id"] = str(getattr(record, "download_hash", "") or row.get("download_id") or "")
                row["tmdb_id"] = str(getattr(record, "tmdbid", "") or row.get("tmdb_id") or "")
                row["poster"] = str(getattr(record, "poster", "") or row.get("poster") or "")
                row["seasons"] = record_seasons or row.get("seasons") or []
                break
        hashes = {str(row.get("download_id") or "").strip().lower() for row in pending if row.get("download_id")}
        completed = {}
        if hashes:
            try:
                module = ModuleManager().get_running_module("QbittorrentModule")
                for server in (module.get_instances() if module else {}).values():
                    for torrent in server.get_completed_torrents(ids=list(hashes)) or []:
                        torrent_hash = str(torrent.get("hash") or "").lower()
                        if torrent_hash not in hashes:
                            continue
                        timestamp = int(torrent.get("completion_on") or 0)
                        completed[torrent_hash] = (datetime.fromtimestamp(timestamp).isoformat(timespec="seconds")
                                                   if timestamp > 0 else datetime.now().isoformat(timespec="seconds"), "qb")
            except Exception as err:
                logger.warning(f"SmartTVPush 读取已完成种子失败：{type(err).__name__}: {err}")
            # MP's successful transfer is evidence for completed torrents already removed from the downloader.
            for torrent_hash in hashes - completed.keys():
                try:
                    transfers = TransferHistoryOper().list_by_hash(torrent_hash) or []
                    successful = [item for item in transfers if getattr(item, "status", None) is True]
                    if successful:
                        completed[torrent_hash] = (str(min(str(item.date) for item in successful)), "mp_transfer")
                except Exception as err:
                    logger.warning(f"SmartTVPush 查询已整理种子失败：{type(err).__name__}: {err}")
        imported = {}
        for row in pending:
            torrent_hash = str(row.get("download_id") or "").lower()
            if torrent_hash not in completed or not row.get("tmdb_id"):
                continue
            try:
                media = SearchChain().recognize_media(tmdbid=int(row["tmdb_id"]), mtype=MediaType.TV)
                existing = self._live_existing(media) if media else None
                present = getattr(existing, "seasons", None) or {}
                seasons = [int(str(value).lstrip("Ss")) for value in row.get("seasons") or []]
                expected = ({int(s): set(eps) for s, eps in row['episode_numbers'].items()}
                            if row.get('episode_numbers') else
                            self._complete_seasons(TmdbApi(language='zh-CN'), row['tmdb_id']))
                if seasons and all(expected.get(s) and set(expected[s]) <= set(present.get(s, present.get(str(s), []))) for s in seasons):
                    imported[torrent_hash] = datetime.now().isoformat(timespec="seconds")
            except (TypeError, ValueError) as err:
                logger.warning(f"SmartTVPush 入库季度信息无效：{err}")
            except Exception as err:
                logger.warning(f"SmartTVPush Emby 入库核验失败：{type(err).__name__}: {err}")
        with self._history_lock:
            latest = self._load_download_history()
            changed = False
            # Re-read before saving so submissions made during downloader I/O are not overwritten.
            for index, row in enumerate(rows):
                if index >= len(latest):
                    break
                target = latest[index]
                for field in ("download_id", "tmdb_id", "poster", "seasons"):
                    if row.get(field) and target.get(field) != row[field]:
                        target[field] = row[field]
                        changed = True
                result = completed.get(str(target.get("download_id") or "").lower())
                if result and not target.get("download_completed_at"):
                    target["download_completed_at"], target["completion_source"] = result
                    changed = True
                if imported.get(str(target.get("download_id") or "").lower()) and not target.get("emby_imported_at"):
                    target["emby_imported_at"] = imported[str(target["download_id"]).lower()]
                    changed = True
            if changed:
                self.save_data("download_history", latest[-1000:])

    def _save_lane_state(self, lane: str, item: dict):
        """Persist a recommendation before its Telegram button can be clicked."""
        state = self.get_data("state") or {}
        state[lane] = item
        self.save_data("state", state)

    def scheduled_run(self):
        self._sync_download_history()
        self._refresh_active_downloads()
        if not self.get_state():
            return
        if self._config["anime"]["enabled"]:
            self._ensure_anime_catalog()
        for lane in self._lanes:
            state = (self.get_data("state") or {}).get(lane) or {}
            # 分类关闭后也要清掉尚未到期的手动推荐，不留下失效按钮。
            if self._config[lane]["enabled"] or state.get("pending"):
                self._run_lane(lane, False)

    def _run_lane(self, lane: str, force: bool):
        if not self._lock.acquire(blocking=False):
            return
        try:
            if not self._disk_status()["allowed"]:
                return
            now = time.time()
            state = self.get_data("state") or {}
            item = state.get(lane) or {}
            if not force and now < float(item.get("next_run_at") or 0):
                return
            self._expire_batch(lane, item)
            setting = self._config[lane]
            if not setting["enabled"]:
                state[lane] = item
                self.save_data("state", state)
                return
            item["pending"] = {}
            item["candidates"] = []
            self._save_lane_state(lane, item)
            pushed = self._select_and_push(lane, setting, item)
            item["last_run_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            item["next_run_at"] = time.time() + setting["interval_minutes"] * 60
            for record in item["pending"].values():
                record["expires_at"] = item["next_run_at"]
            item["last_count"] = pushed
            self._save_lane_state(lane, item)
            self._log(lane, f"本轮完成：{pushed} 部；下轮约 {datetime.fromtimestamp(item['next_run_at']).strftime('%Y-%m-%d %H:%M')}")
        except Exception as err:
            self._log(lane, f"运行失败：{type(err).__name__}: {err}")
        finally:
            self._lock.release()

    def _expire_batch(self, lane: str, item: dict):
        pending = item.get("pending") or {}
        for record in pending.values():
            self._delete_message(record)
        if pending:
            self._log(lane, f"上一批 {len(pending)} 条手动推荐已到期撤回；未点击的不加入不推送列表")
        item["pending"] = {}
        for candidate in item.get("candidates") or []:
            if candidate.get("status") == "pending":
                candidate["status"] = "expired"

    def _candidate_pages(self, lane: str, setting: dict) -> List[dict]:
        tmdb = TmdbApi(language="zh-CN")
        params = {"sort_by": "popularity.desc", "page": 1,
                  "vote_count.gte": 20, "include_adult": "false"}
        if lane == "annual":
            params["first_air_date_year"] = setting["year"]
        if lane == "anime":
            params["with_genres"] = "16"
            params["with_origin_country"] = "JP|KR|US|CA|GB|FR|DE|ES|IT|BE|IE|SE|NO|DK|FI|NL|AT|CH|PL|PT|CZ|HU|GR|RO|UA"
        candidates = []
        # Anime PT lookups focus on popular titles; random pages 1..20 spent requests on
        # obscure shows with little chance of a complete, Chinese-subtitled PT pack.
        pages = random.sample(range(1, 9), 3) if lane == "anime" else random.sample(range(1, 21), 4)
        for page in pages:
            params["page"] = page
            candidates.extend(tmdb.discover_tvs(params) or [])
        if lane == "anime":
            candidates.sort(key=lambda row: (int(row.get("vote_count") or 0),
                                             float(row.get("vote_average") or 0)), reverse=True)
        else:
            random.shuffle(candidates)
        return candidates

    @staticmethod
    def _is_japanese_anime(info: dict) -> bool:
        countries = info.get("origin_country") or []
        genres = info.get("genre_ids") or [g.get('id') for g in info.get('genres') or []]
        supported = {'JP','KR','US','CA','GB','FR','DE','ES','IT','BE','IE','SE','NO','DK','FI','NL','AT','CH','PL','PT','CZ','HU','GR','RO','UA'}
        return bool(supported.intersection(countries)) and 16 in genres

    @staticmethod
    def _season_key(tmdb_id: str, season: int) -> str:
        return f"{tmdb_id}:S{season:02d}"

    @staticmethod
    def _torrent_identity(context) -> dict:
        torrent = context.torrent_info
        return {"title": str(torrent.title or ""), "site": str(torrent.site or "")}

    def _pt_site_ids(self) -> List[int]:
        available = {row["value"] for row in self._site_options()}
        selected = self._config.get("site_ids") or []
        return [site_id for site_id in selected if site_id in available] if selected else sorted(available)

    def _pt_usage(self) -> dict:
        now = time.time()
        usage = self.get_data("pt_usage") or {}
        return {"search": [float(t) for t in usage.get("search", []) if now - float(t) < 86400],
                "token": [float(t) for t in usage.get("token", []) if now - float(t) < 86400],
                "last_at": float(usage.get("last_at") or 0),
                "cooldown_until": float(usage.get("cooldown_until") or 0)}

    def _pt_usage_summary(self) -> dict:
        usage = self._pt_usage()
        movie_attempts = self.get_data("mteam_search_attempts_24h", plugin_id="SmartMoviePush") or []
        movie_annual = self.get_data("mteam_annual_attempts_24h", plugin_id="SmartMoviePush") or []
        now = time.time()
        return {"search_24h": len(usage["search"]), "search_limit": None,
                "token_24h": len(usage["token"]), "token_limit": None,
                "cooldown_until": usage["cooldown_until"],
                "movie_search_24h": sum(isinstance(t, (int, float)) and now - 86400 < t <= now for t in movie_attempts),
                "movie_annual_24h": sum(isinstance(t, (int, float)) and now - 86400 < t <= now for t in movie_annual)}

    def _reserve_pt(self, kind: str, run_counts: dict):
        usage = self._pt_usage()
        now = time.time()
        movie_cooldown = self.get_data("mteam_cooldown_until", plugin_id="SmartMoviePush") or 0
        if isinstance(movie_cooldown, (int, float)) and now < movie_cooldown:
            raise PTBackoff(f"电影插件检测到馒头站限流，等待至 {datetime.fromtimestamp(movie_cooldown):%Y-%m-%d %H:%M}")
        if now < usage["cooldown_until"]:
            raise PTBackoff(f"PT 站点冷却至 {datetime.fromtimestamp(usage['cooldown_until']):%Y-%m-%d %H:%M}")
        # No invented daily/run quota: stop only when the tracker actually rate-limits us.
        # Retain pacing and the real-error cooldown so a single scan cannot hammer the site.
        try:
            PTCoordinator().reserve()
        except PTCoordinatorError as err:
            raise PTBackoff(str(err)) from err
        now = time.time()
        usage[kind].append(now)
        usage["last_at"] = now
        self.save_data("pt_usage", usage)
        run_counts[kind] = run_counts.get(kind, 0) + 1

    def _pt_backoff(self, reason: str):
        usage = self._pt_usage()
        usage["cooldown_until"] = time.time() + self._pt_cooldown_seconds
        self.save_data("pt_usage", usage)
        raise PTBackoff(f"{reason}；暂停 PT 查询 1 小时")

    @staticmethod
    def _missing_seasons(expected: dict, existing) -> dict:
        found = getattr(existing, "seasons", None) or {}
        result = {}
        for season, episodes in expected.items():
            present = normalize_present_episodes(episodes, found.get(season, found.get(str(season), [])))
            if not episodes.issubset(present):
                result[season] = episodes - present
        return result

    @staticmethod
    def _active_tmdb_ids() -> set:
        result = set()
        for torrent in DownloadChain().downloading() or []:
            media = getattr(torrent, "media", None) or {}
            if str(media.get("type") or "").lower() in ("tv", "电视剧", "mediatype.tv") and media.get("tmdbid"):
                result.add(str(media["tmdbid"]))
        return result

    def _refresh_active_downloads(self) -> list:
        try:
            known = {str(row.get("download_id") or "").lower(): row for row in self._load_download_history()
                     if row.get("download_id")}
            active = []
            for torrent in DownloadChain().downloading() or []:
                row = known.get(str(getattr(torrent, "hash", "") or "").lower())
                if row and row.get("lane") in self._lanes:
                    active.append({"lane": row["lane"], "title": row.get("title"),
                                   "seasons": row.get("seasons") or [],
                                   "poster": row.get("poster") or "",
                                   "download_id": row.get("download_id")})
            self.save_data("active_downloads", active)
            return active
        except Exception as err:
            logger.warning(f"SmartTVPush 正在下载任务读取失败：{type(err).__name__}: {err}")
            return self.get_data("active_downloads") or []

    def _complete_seasons(self, tmdb: TmdbApi, tmdb_id: str) -> dict:
        detail = tmdb.get_info(mtype=MediaType.TV, tmdbid=int(tmdb_id)) or {}
        return completed_seasons(detail, lambda season: tmdb.get_tv_season_detail(int(tmdb_id), season))

    @staticmethod
    def _search_contexts(media: MediaInfo, pt_site_ids: List[int], query: str = "") -> list:
        # 优先使用 IMDb ID 精确检索（M-Team 等支持直查，减少译名误差），查空再回退片名。
        chain = SearchChain()
        if query:
            return chain.process(mediainfo=media, keyword=query, sites=pt_site_ids) or []
        imdb_id = str(getattr(media, "imdb_id", "") or "").strip()
        if imdb_id.startswith("tt") and imdb_id[2:].isdigit():
            results = chain.process(mediainfo=media, keyword=imdb_id, sites=pt_site_ids) or []
            if results:
                return results
        return chain.process(mediainfo=media, keyword=media.title, sites=pt_site_ids) or []

    def _verified_pack(self, context, expected: dict, download_chain: DownloadChain,
                       target_year: str = "", require_year: bool = False, single_only: bool = False):
        content, _, files = download_chain.download_torrent(context.torrent_info)
        if not isinstance(content, bytes) or not files:
            # 空文件清单可能是失效种子，不能据此认定整个站点限流。
            return None
        torrent = context.torrent_info
        if not release_year_matches(torrent.title, files, target_year, require_year):
            return None
        if not has_chinese_subtitle_signal(torrent.title, torrent.description,
                                           getattr(torrent, "labels", None), files):
            return None
        coverage = safe_torrent_coverage(files, expected, single_only)
        if not coverage:
            return None
        seasons = sorted(coverage)
        try:
            seeders = max(0, int(torrent.seeders or 0))
        except (TypeError, ValueError):
            seeders = 0
        return {**self._torrent_identity(context), "seasons": seasons,
                "episodes": {str(season): len(coverage[season]) for season in seasons},
                "episode_numbers": {str(s): sorted(eps) for s, eps in coverage.items()},
                "single_only": single_only,
                "seeders": seeders, "site_name": str(torrent.site_name or torrent.site or ""),
                "size": str(torrent.size or ""), "content": content}

    def _select_packs(self, contexts: list, expected: dict, submitted: dict, tmdb_id: str, run_counts: dict,
                      target_year: str = "", require_year: bool = False, single_only: bool = False) -> list:
        available = set(expected)
        if not available:
            return []
        chain = DownloadChain()
        verified = []
        # 先用站点返回的标题/字幕和做种数过滤，再按做种数核验前两条；不能遍历整页逐条请求下载 Token。
        ranked = []
        for context in contexts:
            torrent = context.torrent_info
            if single_only:
                # Cheap title filtering before requesting a PT download token.
                title_coverage = torrent_episode_coverage([str(torrent.title) + '.mkv'])
                if (sum(map(len, title_coverage.values())) != 1 or
                    any(s not in expected or not eps <= expected[s] for s, eps in title_coverage.items())):
                    continue
                if any(f'{tmdb_id}:S{s:02d}E{e:03d}' in submitted for s, eps in title_coverage.items() for e in eps):
                    continue
            if not release_year_matches(torrent.title, [], target_year, require_year):
                continue
            if len(expected) == 1 and not torrent_title_matches_season(torrent.title, next(iter(expected))):
                continue
            if not has_chinese_subtitle_signal(torrent.title, torrent.description,
                                               getattr(torrent, "labels", None), []):
                continue
            try:
                seeders = int(torrent.seeders or 0)
            except (TypeError, ValueError):
                seeders = 0
            if seeders > 0:
                ranked.append((seeders, context))
        for _, context in sorted(ranked, key=lambda row: -row[0])[:2]:
            try:
                self._reserve_pt("token", run_counts)
                pack = self._verified_pack(context, expected, chain, target_year, require_year, single_only)
            except PTBackoff:
                raise
            except Exception as err:
                logger.warning(f"SmartTVPush 种子核验失败 {context.torrent_info.title}: {err}")
                continue
            if pack and set(pack["seasons"]).issubset(available) and not any(k in submitted for k in self._pack_keys(tmdb_id, pack)):
                verified.append((context, pack))
        selected = []
        covered = set()
        for context, pack in sorted(verified, key=lambda row: (-row[1]["seeders"], -len(row[1]["seasons"]))):
            seasons = set(self._pack_keys(tmdb_id, pack))
            if seasons.isdisjoint(covered):
                selected.append((context, pack))
                covered.update(seasons)
        return selected

    @staticmethod
    def _season_summary(packs: list) -> str:
        by_season = {}
        for _, pack in packs:
            for season, numbers in (pack.get("episode_numbers") or {}).items():
                by_season.setdefault(int(season), set()).update(numbers)
        return "、".join(f"S{season:02d} " + ",".join(f"E{e:02d}" for e in sorted(numbers))
                        for season, numbers in sorted(by_season.items()))

    def _select_and_push(self, lane: str, setting: dict, item: dict) -> int:
        if not self._disk_status()["allowed"]:
            return 0
        active_count = sum(row.get("lane") == lane for row in self._refresh_active_downloads())
        if setting["mode"] == "auto" and active_count >= setting["max_active_downloads"]:
            self._log(lane, f"正在下载已达 {setting['max_active_downloads']} 部，本轮不新增")
            return 0
        try:
            candidates = self._candidate_pages(lane, setting)
        except Exception as err:
            self._log(lane, f"TMDB 查询失败：{err}")
            return 0
        if not candidates:
            self._log(lane, "TMDB 本轮未返回候选；下一轮再试")
            return 0
        recent = self.get_data("recent") or {}
        submitted = self.get_data("submitted") or {}
        pending_ids = {str(record.get("tmdb_id")) for other_lane, other in (self.get_data("state") or {}).items()
                       if other_lane != lane for record in (other.get("pending") or {}).values()
                       if record.get("tmdb_id")}
        run_counts = {"search": 0, "token": 0}
        try:
            active_ids = self._active_tmdb_ids()
        except Exception as err:
            self._log(lane, f"下载队列读取失败，停止本轮 PT 搜索：{err}")
            return 0
        pt_site_ids = self._pt_site_ids()
        if not pt_site_ids:
            self._log(lane, "没有可用的私有 PT 站点；请先在 MoviePilot 启用并登录 PT 站点")
            return 0
        telegram_ready = False
        if setting["mode"] == "manual":
            if not all(self._config.get(field) for field in
                       ("telegram_bot_token", "telegram_admin_id", "telegram_channel_id")):
                self._log(lane, "Telegram 未完整配置；候选仍会显示在插件列表，请在通用设置中补齐并检查连接")
            else:
                channel, error = self._telegram_call("getChat", {"chat_id": self._config["telegram_channel_id"]})
                telegram_ready = bool(channel)
                if not telegram_ready:
                    self._log(lane, f"Telegram 频道不可用：{error}；本轮仅保留插件列表，避免重复发送失败")
        now = time.time()
        count = 0
        for info in candidates:
            if count >= setting["batch_size"]:
                break
            if not isinstance(info, dict) or not info.get("id"):
                continue
            if lane == "anime" and not self._is_japanese_anime(info):
                continue
            tmdb_id = str(info["id"])
            recent_key = f"{lane}:{tmdb_id}"
            if tmdb_id in active_ids or tmdb_id in pending_ids or now - float(recent.get(recent_key) or 0) < 24 * 3600:
                continue
            try:
                media = SearchChain().recognize_media(tmdbid=int(tmdb_id), mtype=MediaType.TV) or MediaInfo(tmdb_info=info)
                tmdb = TmdbApi(language="zh-CN")
                expected, single_only = self._download_plan(tmdb, media)
                if not expected:
                    continue
                season = next(iter(expected))
                self._reserve_pt("search", run_counts)
                # 查无资源也记入 24 小时去重，避免下一轮反复搜同一部剧。
                recent[recent_key] = time.time()
                contexts = self._search_contexts(media, pt_site_ids)
                contexts = [ctx for ctx in contexts if getattr(ctx, "torrent_info", None)
                            and getattr(ctx, "media_info", None)
                            and str(ctx.media_info.tmdb_id) == tmdb_id]
                if not contexts:
                    continue
                strict_year = (lane == "anime" and season == 1
                               and self._catalog_store().has_title_collision(tmdb_id, info.get("name") or info.get("title")))
                packs = self._select_packs(contexts, expected, submitted, tmdb_id, run_counts,
                                           target_year=str(info.get("first_air_date") or "")[:4],
                                           require_year=strict_year, single_only=single_only)
                if not packs:
                    continue
                summary = self._season_summary(packs)
                poster = str(media.get_poster_image() or "")
                candidate = {"tmdb_id": tmdb_id, "title": media.title_year,
                             "poster": poster, "rating": info.get("vote_average"),
                             "key": "", "status": "submitted" if setting["mode"] == "auto" else "pending",
                             "packs": [{k: v for k, v in pack.items() if k != "content"} for _, pack in packs]}
                if setting["mode"] == "auto":
                    successful = []
                    for context, pack in packs:
                        if active_count >= setting["max_active_downloads"]:
                            break
                        if not self._disk_status()["allowed"]:
                            self._log(lane, "磁盘空间保护已暂停新增下载")
                            break
                        self._submission_guard(media, pack)
                        download_id, error = DownloadChain().download_single(
                            context=context, torrent_content=pack["content"],
                            source=self.__class__.__name__, username=self.plugin_name,
                            label="MOVIEPILOT,智能下载电视剧", return_detail=True)
                        if not download_id:
                            self._log(lane, f"{media.title_year} {pack['seasons']} 下载提交失败：{error or '未知错误'}")
                            continue
                        self._mark_submitted(submitted, tmdb_id, pack, download_id)
                        self._record_download(lane, media, pack, "auto", str(download_id))
                        active_count += 1
                        successful.append(pack)
                        # Submit one task per series, then let live inventory decide the next gap.
                        break
                    if not successful:
                        continue
                    candidate["packs"] = [{k: v for k, v in pack.items() if k != "content"} for pack in successful]
                    self._log(lane, f"{media.title_year} 已提交资源：{self._season_summary([(None, pack) for pack in successful])}")
                else:
                    key = secrets.token_hex(8)
                    candidate["key"] = key
                    record = {"tmdb_id": tmdb_id, "title": media.title_year,
                              "query": media.title,
                              "packs": [{k: v for k, v in pack.items() if k != "content"} for _, pack in packs],
                              "chat_id": self._config.get("telegram_channel_id"),
                              "expires_at": time.time() + 24 * 3600}
                    item["pending"][key] = record
                    item["candidates"].append(candidate)
                    self._save_lane_state(lane, item)
                    source, result = self._send_message(media, packs, lane, key, poster) if telegram_ready else (None, None)
                    if result:
                        record.update({"source": source, "message_id": result.get("message_id"),
                                       "chat_id": result.get("chat_id")})
                        self._save_lane_state(lane, item)
                        self._log(lane, f"{media.title_year} 完整季度 {summary} 已同步到 Telegram 和插件候选列表")
                    else:
                        if telegram_ready:
                            self._log(lane, f"{media.title_year} Telegram 发送失败；本轮停止向频道发送，仍可在插件候选列表手动提交")
                        telegram_ready = False
                if setting["mode"] == "auto":
                    item["candidates"].append(candidate)
                    self._save_lane_state(lane, item)
                recent[recent_key] = now
                count += 1
            except PTBackoff as err:
                self._log(lane, str(err))
                break
            except Exception as err:
                self._log(lane, f"TMDB {tmdb_id} 处理失败：{type(err).__name__}: {err}")
        self.save_data("recent", recent)
        self.save_data("submitted", submitted)
        return count

    def _telegram_call(self, method: str, data: dict, timeout: int = 12) -> Tuple[Optional[Any], str]:
        token = self._config.get("telegram_bot_token")
        if not token:
            return None, "请先设置专属机器人 Token"
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/{method}", json=data,
                timeout=timeout, proxies=settings.PROXY)
            body = response.json()
            if body.get("ok"):
                return body.get("result"), ""
            # Telegram 返回的 description 不含 Token；绝不记录异常对象或请求 URL。
            return None, str(body.get("description") or "Telegram API 返回失败")[:180]
        except (requests.RequestException, ValueError):
            return None, "连接 Telegram API 失败，请检查网络或代理"

    def _api_telegram_check(self, payload: dict = Body(default={})) -> dict:
        if not self._config.get("telegram_admin_id") or not self._config.get("telegram_channel_id"):
            return {"success": False, "message": "请先保存管理员数字 ID 和频道 ID"}
        bot, error = self._telegram_call("getMe", {})
        if not bot:
            return {"success": False, "message": error}
        channel, error = self._telegram_call("getChat", {"chat_id": self._config["telegram_channel_id"]})
        if not channel:
            return {"success": False, "message": error}
        member, error = self._telegram_call("getChatMember", {
            "chat_id": channel["id"], "user_id": bot["id"]})
        if not member:
            return {"success": False, "message": error}
        if member.get("status") not in ("administrator", "creator") or not member.get("can_post_messages", True):
            return {"success": False, "message": "请先把机器人设为频道管理员并允许发布消息"}
        return {"success": True, "message": f"连接正常：@{bot.get('username', '')} → {channel.get('title', channel['id'])}"}

    def _poll_telegram(self):
        if not self.get_state() or not self._config.get("telegram_bot_token"):
            return
        if not self._tg_poll_lock.acquire(blocking=False):
            return
        try:
            offset = int(self.get_data("telegram_offset") or 0)
            updates, error = self._telegram_call("getUpdates", {
                "offset": offset, "limit": 100, "timeout": 0,
                "allowed_updates": ["callback_query"]}, timeout=8)
            if updates is None:
                last_error = float(self.get_data("telegram_poll_error_at") or 0)
                if time.time() - last_error >= 300:
                    self._log("Telegram", f"按钮监听失败：{error}")
                    self.save_data("telegram_poll_error_at", time.time())
                return
            for update in updates:
                update_id = int(update.get("update_id") or 0)
                if update_id < offset:
                    continue
                try:
                    self._handle_telegram_callback(update.get("callback_query") or {})
                except Exception as err:
                    self._log("Telegram", f"按钮处理异常：{type(err).__name__}；可再次点击按钮重试")
                offset = update_id + 1
                self.save_data("telegram_offset", offset)
        finally:
            self._tg_poll_lock.release()

    def _handle_telegram_callback(self, callback: dict):
        data = str(callback.get("data") or "")
        if not data.startswith("stv|download|"):
            return
        callback_id = callback.get("id")
        user_id = str((callback.get("from") or {}).get("id") or "")
        chat_id = str(((callback.get("message") or {}).get("chat") or {}).get("id") or "")
        parts = data.split("|")
        if len(parts) != 5 or parts[2] not in self._lanes:
            return
        lane, key = parts[2], parts[3]
        try:
            pack_index = int(parts[4])
        except ValueError:
            return
        record = (((self.get_data("state") or {}).get(lane) or {}).get("pending") or {}).get(key)
        if user_id != self._config.get("telegram_admin_id"):
            self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                        "text": "点击账号不是设置中的管理员", "show_alert": True})
            self._log(lane, "Telegram：点击账号与管理员 ID 不符，已拒绝")
            return
        if not record:
            candidate = next((row for row in (((self.get_data("state") or {}).get(lane) or {}).get("candidates") or [])
                              if row.get("key") == key), None)
            if candidate and (candidate.get("status") == "submitted"
                              or pack_index in (candidate.get("submitted_indices") or [])):
                self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                            "text": "这季已提交 MoviePilot 下载队列"})
                return
            self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                        "text": "这条推荐已过期或尚未入队，请点击新推荐", "show_alert": True})
            self._log(lane, "Telegram：管理员点击的推荐不在待确认队列，可能是旧消息")
            return
        if time.time() > float(record.get("expires_at") or 0):
            self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                        "text": "这条推荐已到期，请等待下一批", "show_alert": True})
            self._log(lane, "Telegram：管理员点击的推荐已到期")
            return
        if chat_id != str(record.get("chat_id")):
            self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                        "text": "按钮不在配置的接收频道", "show_alert": True})
            self._log(lane, "Telegram：按钮所在频道与推荐记录不符，已拒绝")
            return
        self._telegram_call("answerCallbackQuery", {"callback_query_id": callback_id,
                                                    "text": "正在核验并提交完整季度"})
        self._confirm_download(lane, key, pack_index)

    def _send_message(self, media, packs, lane: str, key: str, poster: str = ""):
        if not all(self._config.get(field) for field in
                   ("telegram_bot_token", "telegram_admin_id", "telegram_channel_id")):
            self._log("Telegram", "未配置专属机器人 Token、管理员数字 ID 或频道 ID")
            return None, None
        resources = "\n".join(f"S{'/S'.join(f'{s:02d}' for s in pack['seasons'])}：{html.escape(pack['title'])}（做种 {pack['seeders']}）"
                              for _, pack in packs)
        text = (f"<b>{html.escape(media.title_year)}</b>\n分类：{lane}\n完整季度：{self._season_summary(packs)}"
                f"\n资源：\n{resources}\n到期后自动撤回，未点击可再次推荐。")
        buttons = [[{"text": f"下载 S{'/S'.join(f'{s:02d}' for s in pack['seasons'])} · 做种 {pack['seeders']}",
                     "callback_data": f"stv|download|{lane}|{key}|{index}"}]
                   for index, (_, pack) in enumerate(packs)]
        message = "📺 智能下载电视剧资源_惹咪之北\n" + text
        common = {"chat_id": self._config["telegram_channel_id"],
                  "parse_mode": "HTML", "reply_markup": {"inline_keyboard": buttons}}
        photo = telegram_poster_url(poster)
        result, error = (self._telegram_call("sendPhoto", {**common, "photo": photo, "caption": message}, timeout=15)
                         if photo and len(message) <= 1024 else (None, "海报地址不可用或说明过长"))
        if not result:
            if photo:
                self._log(lane, f"Telegram 海报发送失败，改发文字推荐：{error}")
            result, error = self._telegram_call("sendMessage", {
                **common, "text": message, "disable_web_page_preview": True})
        if not result:
            self._log(lane, f"Telegram 发送到频道失败：{error}")
            return None, None
        return "own_bot", {"message_id": result.get("message_id"),
                           "chat_id": (result.get("chat") or {}).get("id")}

    def _delete_message(self, record: dict):
        if not record.get("message_id"):
            return
        if record.get("source") != "own_bot":
            module = ModuleManager().get_running_module("TelegramModule")
            if module:
                for conf in (module.get_configs() or {}).values():
                    client = module.get_instance(conf.name)
                    if client:
                        try:
                            client.delete_msg(message_id=int(record["message_id"]), chat_id=record.get("chat_id"))
                        except Exception:
                            pass
                        break
            return
        result, error = self._telegram_call("deleteMessage", {
            "chat_id": record.get("chat_id"), "message_id": int(record["message_id"])})
        if not result:
            self._log("Telegram", f"撤回消息失败：{error}")

    def _confirm_download(self, lane: str, key: str, pack_index: int) -> dict:
        if not self._disk_status()["allowed"]:
            return {"success": False, "message": "磁盘空间保护已暂停下载，请先清理空间"}
        if sum(row.get("lane") == lane for row in self._refresh_active_downloads()) >= self._config[lane]["max_active_downloads"]:
            return {"success": False, "message": "此分类正在下载的任务已达到上限"}
        with self._lock:
            state = self.get_data("state") or {}
            item = state.get(lane) or {}
            record = (item.get("pending") or {}).get(key)
            candidate = next((row for row in (item.get("candidates") or []) if row.get("key") == key), None)
            if not record and candidate and (candidate.get("status") == "submitted"
                                             or pack_index in (candidate.get("submitted_indices") or [])):
                task = (candidate.get("download_ids") or {}).get(str(pack_index))
                return {"success": True, "message": "这个季度已提交 MoviePilot 下载队列，无需重复点击",
                        "download_id": task}
            if not record or time.time() > float(record.get("expires_at") or 0):
                self._log(lane, "点击了已到期的推荐；未提交下载")
                return {"success": False, "message": "推荐已到期"}
            if not self.get_state():
                self._log(lane, "插件已关闭；未提交下载")
                return {"success": False, "message": "插件已关闭"}
            if self._config[lane]["mode"] != "manual":
                return {"success": False, "message": "当前分类不是手动模式"}
            packs = record.get("packs") or []
            if not 0 <= pack_index < len(packs):
                return {"success": False, "message": "季度资源不存在"}
            if pack_index in (record.get("submitted_indices") or []):
                task = (record.get("download_ids") or {}).get(str(pack_index))
                return {"success": True, "message": "这个季度已提交 MoviePilot 下载队列，无需重复点击",
                        "download_id": task}
            tmdb_id = record["tmdb_id"]
            try:
                if tmdb_id in self._active_tmdb_ids():
                    return {"success": False, "message": "该剧已有下载任务，避免重复提交"}
            except Exception as err:
                return {"success": False, "message": f"下载队列读取失败：{err}"}
            wanted = packs[pack_index]
            try:
                media = SearchChain().recognize_media(tmdbid=int(tmdb_id), mtype=MediaType.TV)
                if not media:
                    return {"success": False, "message": "无法识别剧集"}
                expected, single_only = self._download_plan(TmdbApi(language="zh-CN"), media)
            except Exception as err:
                return {"success": False, "message": f"Emby 入库核验失败：{err}"}
            season = next(iter(expected), None)
            if season is None or wanted.get("seasons") != [season]:
                return {"success": False, "message": "请先将前一季完整入库 Emby，再下载后续季度；旧推荐请等待下轮更新"}
            expected = {season: expected[season]}
            pt_site_ids = self._pt_site_ids()
            if not pt_site_ids:
                return {"success": False, "message": "没有可用 PT 站点"}
            run_counts = {"search": 0, "token": 0}
            try:
                self._reserve_pt("search", run_counts)
                contexts = self._search_contexts(media, pt_site_ids, record.get("query") or "")
            except PTBackoff as err:
                self._log(lane, str(err))
                return {"success": False, "message": str(err)}
            contexts = [ctx for ctx in contexts if getattr(ctx, "media_info", None)
                        and str(ctx.media_info.tmdb_id) == tmdb_id]
            if not contexts:
                self._log(lane, f"{record['title']} 资源已失效；下轮仍可再次推荐")
                return {"success": False, "message": "资源已失效"}
            submitted = self.get_data("submitted") or {}
            context = next((ctx for ctx in contexts if getattr(ctx, "torrent_info", None)
                            and self._torrent_identity(ctx) == {"title": wanted.get("title"), "site": wanted.get("site")}), None)
            if not context:
                self._log(lane, f"{record['title']} 原推荐资源 {wanted.get('title')} 已失效")
                return {"success": False, "message": "原推荐资源已失效"}
            try:
                self._reserve_pt("token", run_counts)
                current = self._verified_pack(context, expected, DownloadChain(),
                                              target_year=str(getattr(media, 'year', '') or ''),
                                              require_year=season == 1 and self._catalog_store().has_title_collision(tmdb_id, media.title),
                                              single_only=single_only)
            except PTBackoff as err:
                self._log(lane, str(err))
                return {"success": False, "message": str(err)}
            if not current or current["seasons"] != wanted.get("seasons"):
                self._log(lane, f"{record['title']} 原推荐资源完整季度已变化，跳过")
                return {"success": False, "message": "完整季度或中文字幕标记已变化"}
            try:
                self._submission_guard(media, current)
            except Exception as err:
                return {'success': False, 'message': str(err)}
            download_id, error = DownloadChain().download_single(
                context=context, torrent_content=current["content"], source=self.__class__.__name__,
                username=self.plugin_name, label="MOVIEPILOT,智能下载电视剧", return_detail=True)
            if not download_id:
                self._log(lane, f"{record['title']} {current['seasons']} 手动提交失败：{error or '未知错误'}")
                return {"success": False, "message": str(error or "下载提交失败")[:180]}
            self._mark_submitted(submitted, tmdb_id, current, download_id)
            self.save_data("submitted", submitted)
            self._record_download(lane, media, current, "manual", str(download_id))
            record.setdefault("submitted_indices", []).append(pack_index)
            record.setdefault("download_ids", {})[str(pack_index)] = str(download_id)
            for candidate in item.get("candidates") or []:
                if candidate.get("key") == key:
                    candidate.setdefault("submitted_indices", []).append(pack_index)
                    candidate.setdefault("download_ids", {})[str(pack_index)] = str(download_id)
                    if len(record["submitted_indices"]) >= len(packs):
                        candidate["status"] = "submitted"
                    break
            if len(record["submitted_indices"]) >= len(packs):
                self._delete_message(record)
                item["pending"].pop(key, None)
            state[lane] = item
            self.save_data("state", state)
            summary = self._season_summary([(context, current)])
            self._log(lane, f"{record['title']} 手动确认，已提交完整季度：{summary}")
            return {"success": True, "message": f"已提交 MoviePilot 下载队列：{summary}",
                    "download_id": str(download_id)}


    def _api_update_check(self) -> dict:
        from .self_updater import check_github_update
        try:
            return {"success": True, "data": check_github_update("SmartTVPush", self.plugin_version)}
        except Exception as e:
            return {"success": False, "message": f"检查更新失败：{e}"}

    def _api_update_apply(self) -> dict:
        from .self_updater import apply_github_update
        import os
        try:
            res = apply_github_update("smarttvpush", os.path.dirname(os.path.abspath(__file__)))
            return {"success": True, **res}
        except Exception as e:
            return {"success": False, "message": f"更新失败：{e}"}
