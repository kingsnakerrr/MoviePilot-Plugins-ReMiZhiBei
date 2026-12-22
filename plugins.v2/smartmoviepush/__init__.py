import base64
import hashlib
import html
import json
import math
import calendar
import os
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import pytz
import requests
from telebot import TeleBot, types as telegram_types
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Body, Response

from app.chain.download import DownloadChain
from app.chain.search import SearchChain
from app.chain.subscribe import SubscribeChain
from app.db.subscribe_oper import SubscribeOper
from app.chain.tmdb import TmdbChain
from app.core.config import settings
from app.core.context import Context, MediaInfo, TorrentInfo
from app.core.event import Event, eventmanager
from app.core.metainfo import MetaInfo
from app.core.module import ModuleManager
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.db.site_oper import SiteOper
from app.db.transferhistory_oper import TransferHistoryOper
from app.helper.sites import SitesHelper
from app.helper.torrent import TorrentHelper
from app.log import logger
from app.modules.indexer.spider.mtorrent import MTorrentSpider
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaSource, MediaType, MessageChannel, SystemConfigKey
from app.utils.string import StringUtils
from app.utils.http import RequestUtils

from . import candidate_pool
from . import no_resource_policy as miss_policy
from .torrent_preflight import validate_movie_files
from .pt_coordinator import PTCoordinator, PTCoordinatorError
from .seed_policy import enough_seeders
from app.modules.douban.apiv2 import DoubanApi
from .douban_catalog_db import (
    DOUBAN_COUNTRIES,
    DOUBAN_GENRES,
    DOUBAN_SORTS,
    DoubanCatalogDB,
    normalize_title as _normalize_douban_title,
    parse_douban_item,
)
from .dispatch_policy import (
    interleave_candidates,
    rotated_plans,
    scan_budget_exhausted,
    transient_cooldown_until,
)


class PTSearchUnavailable(RuntimeError):
    """站点请求失败或限流；不能当作电影确实没有资源缓存。"""


class SearchOutcome:
    """一次站点搜索的分类结果。

    旧版本把「站点无种子」和「种子被过滤规则拒绝」都记成同一种无资源状态，
    导致随机池被逐步封存。这里把两者分开，交给 no_resource_policy 决定冷却时间。
    """

    __slots__ = ("contexts", "raw_count", "matched_count", "kind", "detail")

    def __init__(self, contexts, raw_count: int = 0, matched_count: int = 0,
                 kind: str = "", detail: str = ""):
        self.contexts = contexts or []
        self.raw_count = int(raw_count or 0)
        self.matched_count = int(matched_count or 0)
        self.kind = kind or ""
        self.detail = detail or ""

    def __bool__(self) -> bool:
        return bool(self.contexts)


class SmartMoviePush(_PluginBase):
    plugin_name = "智能下载电影资源_惹咪之北"
    plugin_desc = "基于豆瓣榜单与全分类片库（免登录、防反爬），支持可拖动分组与评分/评价人数筛选，精准映射 TMDB/IMDb 后推送或自动下载。"
    plugin_icon = "Telegram_A.png"
    plugin_version = "1.2.27"
    plugin_author = "kingsnakerrr"
    author_url = "https://github.com/kingsnakerrr"
    plugin_config_prefix = "smartmoviepush_"
    plugin_order = 61
    auth_level = 1

    _enabled = False
    _torrent_category = "moviedownload_rmzb_test"
    _plugin_repo_url = "https://github.com/kingsnakerrr/MoviePilot-Plugins-ReMiZhiBei/"
    _plugin_package_url = "https://raw.githubusercontent.com/kingsnakerrr/MoviePilot-Plugins-ReMiZhiBei/main/package.v2.json"
    _catalog_db_instance: Optional[DoubanCatalogDB] = None
    _active_search_probe: Optional[Dict[str, Any]] = None
    _catalog_sync_lock = threading.Lock()
    _subscribe_job_lock = threading.Lock()
    _subscribe_job_state: Dict[str, Any] = {
        "running": False, "total": 0, "done": 0, "added": 0, "existed": 0,
        "failed": 0, "message": "", "started_at": "", "finished_at": "",
    }
    _catalog_cancel_event = threading.Event()
    _catalog_sync_state: Dict[str, Any] = {
        "running": False, "phase": "", "current_year": 0, "done_years": 0, "total_years": 0,
        "fetched": 0, "upserted": 0, "percent": 0, "message": "", "error": "",
        "started_at": "", "finished_at": "", "cancel_requested": False, "params": {},
    }
    _auto_push = False
    _auto_download = True
    _auto_subscribe_new_no_resource = True
    _random_download_enabled = True
    _onlyonce = False
    _cron = "0 * * * *"
    _push_interval_minutes = 60
    _limit = 25
    _test_limit = 2
    _site_id = 1
    _site_ids = [1]
    _excluded_countries = ["印度"]
    _queue_pause_threshold = 100
    _default_bucket_rules = [
        {"key": "new", "label": "新片热门", "enabled": True, "count": 4, "min_score": 4.5, "min_votes": 100, "desc": "近1年热映/新片优先（支持低分高热度大片）"},
        {"key": "recent", "label": "近期口碑", "enabled": True, "count": 4, "min_score": 5.0, "min_votes": 100, "desc": "近1~5年豆瓣口碑佳作"},
        {"key": "classic", "label": "经典热门", "enabled": True, "count": 12, "min_score": 6.0, "min_votes": 500, "desc": "5年以上经典高热度大片（如变形金刚）"},
        {"key": "random", "label": "随机发现", "enabled": True, "count": 5, "min_score": 4.5, "min_votes": 100, "desc": "全库随机探索挖掘漏网好片"},
    ]
    _bucket_rules: List[Dict[str, Any]] = []
    _new_count = 8
    _recent_count = 4
    _classic_count = 4
    _random_count = 4
    _dedupe_days = 30
    _min_score = 6.0
    _min_votes = 100
    _max_active_downloads = 20
    _max_searches = 25
    _min_seeders = 10
    # 0.9.79：随机池改为按年份/排序分区轮转，可覆盖整个 TMDB 电影库，而不再只抽样固定页面。
    _all_library_enabled = True
    _all_library_start_year = 1950
    _random_probe_limit = 60

    # 随机池状态与「规则指纹」的持久化键
    _lottery_key = "random_pool_state"
    _search_misses_key = "search_misses"
    _telegram_enabled = False
    _telegram_source = ""
    _telegram_admins_override = ""
    _telegram_chat_id_override = ""
    _custom_telegram_bot = None
    _custom_telegram_token = ""
    _custom_telegram_thread = None
    _custom_telegram_lock = threading.RLock()
    _disk_guard_enabled = False
    _disk_guard_path = "/home"
    _disk_guard_threshold_gb = 300
    _disk_guard_recover_gb = 350
    _scheduler = None
    _running_lock = threading.Lock()
    # 队列处理本身持锁时会更新无资源冷却记录；该路径会再次进入队列相关
    # 方法，因此必须使用可重入锁。普通 Lock 会在首个无资源候选处永久死锁。
    _queue_lock = threading.RLock()
    _submission_lock = threading.Lock()
    _plugin_log_lock = threading.RLock()
    _history_archive_lock = threading.RLock()
    _library_snapshot_lock = threading.RLock()
    _library_snapshot = None
    _library_snapshot_time = 0.0
    _allowed_languages = {
        "zh", "cn", "yue", "en", "ja", "ko", "fr", "de", "es", "it", "pt",
        "nl", "sv", "no", "da", "fi", "pl", "cs", "hu", "tr", "ru",
        "ro", "el", "sr", "hr", "sk", "sl", "bg", "uk", "is", "et", "lv", "lt",
    }
    _pending_key = "pending_downloads"
    _pushed_key = "pushed_tmdb_ids"
    _scan_cache_key = "scan_cache"
    _suppressed_key = "suppressed_movies"
    _daily_messages_key = "daily_messages"
    _download_queue_key = "download_queue"
    _catalog_push_history_key = "catalog_push_history"
    _queue_annual_first_key = "queue_annual_first"
    _no_resource_key = "no_resource_movies"
    _resource_recheck_key = "no_resource_recheck"
    _resource_recheck_lock = threading.Lock()
    _download_history_key = "download_history"
    _plugin_logs_key = "plugin_logs"
    _error_alerts_key = "error_alerts"
    _error_alert_lock = threading.RLock()
    _run_status_key = "run_status"
    _annual_last_check_key = "annual_last_check_at"
    _daily_summary_key = "daily_completion_summary"
    # 访问密码只从环境变量读取，源码中不再保存盐与摘要（见 _ensure_access_password）。
    _access_auth_key = "access_auth"
    _access_sessions_key = "access_sessions"
    _history_backfill_key = "download_history_backfilled_v2"
    _candidate_cursor_key = "candidate_cursor"
    _disk_guard_state_key = "disk_guard_state"
    _disk_scan_key = "disk_usage_scan"
    _disk_guard_lock = threading.Lock()
    _monthly_tasks_key = "monthly_movie_tasks"
    _pt_request_lock = threading.RLock()
    _pt_request_log_key = "mteam_search_attempts_24h"
    _pt_annual_request_log_key = "mteam_annual_attempts_24h"
    _pt_cooldown_key = "mteam_cooldown_until"
    _pt_limit_paused_key = "mteam_daily_limit_paused"
    _pt_annual_daily_limit = 300
    _pt_total_daily_limit = 750
    _pt_next_request_at = 0.0
    _pt_cooldown_until = 0.0
    _monthly_tasks_lock = threading.RLock()
    _monthly_scan_lock = threading.Lock()
    _monthly_archive_lock = threading.RLock()
    _monthly_resource_lock = threading.Lock()
    _monthly_resource_job_lock = threading.RLock()
    _monthly_resource_job = {}
    _monthly_batch_lock = threading.Lock()
    _monthly_batch_job = {}

    def init_plugin(self, config: dict = None):
        self.stop_service()
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._auto_push = bool(config.get("auto_push", False))
        self._auto_download = True
        self._auto_subscribe_new_no_resource = bool(config.get("auto_subscribe_new_no_resource", True))
        self._random_download_enabled = True
        self._annual_dispatch_enabled = bool(config.get("annual_dispatch_enabled", False))
        self._annual_dispatch_count = max(1, min(int(config.get("annual_dispatch_count") or 5), 50))
        self._annual_max_active_downloads = max(1, min(int(config.get("annual_max_active_downloads") or 5), 50))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._push_interval_minutes = self._normalize_push_interval(
            config.get("push_interval_minutes") or self._interval_from_cron(config.get("cron"))
        )
        self._cron = self._cron_for_interval(self._push_interval_minutes)
        self._limit = max(1, min(int(config.get("limit") or 20), 50))
        self._test_limit = max(1, min(int(config.get("test_limit") or 2), 50))
        raw_site_ids = config.get("site_ids")
        if not isinstance(raw_site_ids, list):
            raw_site_ids = str(raw_site_ids or config.get("site_id") or 1).replace(";", ",").split(",")
        self._site_ids = []
        for value in raw_site_ids:
            try:
                site_id = int(value)
                if site_id > 0 and site_id not in self._site_ids:
                    self._site_ids.append(site_id)
            except (TypeError, ValueError):
                continue
        if not self._site_ids:
            self._site_ids = [1]
        self._site_id = self._site_ids[0]
        self._queue_pause_threshold = max(0, int(config.get("queue_pause_threshold") if config.get("queue_pause_threshold") is not None else 100))
        raw_excl = config.get("excluded_countries")
        if raw_excl is None:
            self._excluded_countries = ["印度"]
        elif isinstance(raw_excl, list):
            self._excluded_countries = [str(c).strip() for c in raw_excl if str(c).strip()]
        else:
            self._excluded_countries = [c.strip() for c in str(raw_excl).replace("，", ",").replace(";", ",").split(",") if c.strip()]
        # 只在内存中暂存本次站点搜索返回的下载上下文，不把带私站凭据的链接写入 SQLite。
        self._monthly_resource_contexts = {}
        self._new_count = max(0, int(config.get("new_count", 8)))
        self._recent_count = max(0, int(config.get("recent_count", 4)))
        self._classic_count = max(0, int(config.get("classic_count", 4)))
        self._random_count = max(0, int(config.get("random_count", 4)))
        self._bucket_rules = self._normalize_bucket_rules(config.get("bucket_rules"))
        self._dedupe_days = max(1, int(config.get("dedupe_days", 30)))
        self._min_score = max(0.0, float(config.get("min_score", 6.0)))
        self._min_votes = max(0, int(config.get("min_votes", 100)))
        self._max_active_downloads = max(1, min(int(config.get("max_active_downloads") or 20), 100))
        self._max_searches = max(1, min(int(config.get("max_searches") or 25), 200))
        raw_daily = config.get("pt_daily_limit")
        self._pt_total_daily_limit = max(0, min(int(750 if raw_daily is None else raw_daily), 5000))
        try:
            self._min_seeders = max(0, min(int(config.get("min_seeders", 10)), 10000))
        except (TypeError, ValueError):
            self._min_seeders = 10
        self._all_library_enabled = bool(config.get("all_library_enabled", True))
        try:
            self._all_library_start_year = max(1900, min(2100, int(config.get("all_library_start_year") or 1950)))
        except (TypeError, ValueError):
            self._all_library_start_year = 1950
        try:
            self._random_probe_limit = max(5, min(int(config.get("random_probe_limit") or 60), 300))
        except (TypeError, ValueError):
            self._random_probe_limit = 60
        self._telegram_enabled = bool(config.get("telegram_enabled", False))
        self._telegram_source = str(config.get("telegram_source") or "").strip()
        self._telegram_admins_override = str(config.get("telegram_admins_override") or "").strip()
        self._telegram_chat_id_override = str(config.get("telegram_chat_id_override") or "").strip()
        self._configure_custom_telegram_bot()
        self._disk_guard_enabled = bool(config.get("disk_guard_enabled", False))
        self._disk_guard_path = str(config.get("disk_guard_path") or "/home").strip()
        self._disk_guard_threshold_gb = max(1, int(config.get("disk_guard_threshold_gb") or 300))
        self._disk_guard_recover_gb = max(
            self._disk_guard_threshold_gb + 1,
            int(config.get("disk_guard_recover_gb") or 350),
        )

        self._ensure_access_password()

        # 旧版本只把下载写进 MoviePilot 下载历史，没有保存到插件页面。
        # 升级时自动补录一次；失败不会写完成标记，下次加载会继续尝试。
        self._backfill_download_history()
        self._migrate_legacy_organized_history()
        if self._enabled:
            self._annual_start()
        threading.Thread(target=self._archive_existing_monthly_scans, daemon=True).start()

        if self._onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._scheduler.add_job(
                self.run_once,
                "date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=8),
                kwargs={"limit": self._test_limit, "test_mode": True},
                id="SmartMoviePush",
                replace_existing=True,
            )
            self._onlyonce = False
            self.update_config(self._current_config())
            self._scheduler.start()

    def _current_config(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "auto_push": self._auto_push,
            "auto_download": self._auto_download,
            "auto_subscribe_new_no_resource": self._auto_subscribe_new_no_resource,
            "random_download_enabled": self._random_download_enabled,
            "annual_dispatch_enabled": self._annual_dispatch_enabled,
            "annual_dispatch_count": self._annual_dispatch_count,
            "annual_max_active_downloads": self._annual_max_active_downloads,
            "onlyonce": False,
            "cron": self._cron,
            "push_interval_minutes": self._push_interval_minutes,
            "limit": self._limit,
            "test_limit": self._test_limit,
            "site_id": self._site_id,
            "site_ids": self._site_ids,
            "excluded_countries": self._excluded_countries,
            "queue_pause_threshold": self._queue_pause_threshold,
            "new_count": self._new_count,
            "recent_count": self._recent_count,
            "classic_count": self._classic_count,
            "random_count": self._random_count,
            "bucket_rules": self._normalize_bucket_rules(self._bucket_rules),
            "dedupe_days": self._dedupe_days,
            "min_score": self._min_score,
            "min_votes": self._min_votes,
            "max_active_downloads": self._max_active_downloads,
            "max_searches": self._max_searches,
            "pt_daily_limit": self._pt_total_daily_limit,
            "min_seeders": self._min_seeders,
            "all_library_enabled": self._all_library_enabled,
            "all_library_start_year": self._all_library_start_year,
            "random_probe_limit": self._random_probe_limit,
            "telegram_enabled": self._telegram_enabled,
            "telegram_source": self._telegram_source,
            "telegram_admins_override": self._telegram_admins_override,
            "telegram_chat_id_override": self._telegram_chat_id_override,
            "disk_guard_enabled": self._disk_guard_enabled,
            "disk_guard_path": self._disk_guard_path,
            "disk_guard_threshold_gb": self._disk_guard_threshold_gb,
            "disk_guard_recover_gb": self._disk_guard_recover_gb,
        }

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": command, "event": EventType.PluginAction,
            "desc": description, "category": "",
            "data": {"action": action},
        } for command, description, action in (
            ("/smartmovietest", "电影下载统计与菜单", "smartmovietest_menu"),
            ("/smartcontroltest", "控制随机与年度下载", "smartmovietest_control"),
            ("/smartstatustest", "查看电影下载状态", "smartmovietest_status"),
            ("/smartdisktest", "查看硬盘使用与剩余", "smartmovietest_disk"),
        )]

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        return "vue", "dist/assets"

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/auth_check", "endpoint": self._api_auth_check,
             "methods": ["POST"], "auth": "bear", "summary": "检查插件访问密码会话"},
            {"path": "/auth_unlock", "endpoint": self._api_auth_unlock,
             "methods": ["POST"], "auth": "bear", "summary": "使用密码解锁插件"},
            {"path": "/auth_lock", "endpoint": self._api_auth_lock,
             "methods": ["POST"], "auth": "bear", "summary": "锁定当前浏览器会话"},
            {"path": "/secure_status", "endpoint": self._api_secure_status,
             "methods": ["POST"], "auth": "bear", "summary": "获取受密码保护的插件界面数据"},
            {"path": "/secure_history", "endpoint": self._api_secure_history,
             "methods": ["POST"], "auth": "bear", "summary": "按日期分页查看本插件下载记录"},
            {"path": "/secure_monthly", "endpoint": self._api_secure_monthly,
             "methods": ["POST"], "auth": "bear", "summary": "分页查看月份任务的完整候选名单"},
            {"path": "/ui_config", "endpoint": self._api_ui_config,
             "methods": ["POST"], "auth": "bear", "summary": "保存 Telegram 覆盖设置"},
            {"path": "/ui_action", "endpoint": self._api_ui_action,
             "methods": ["POST"], "auth": "bear", "summary": "执行插件界面操作"},
            {"path": "/poster", "endpoint": self._api_poster_proxy,
             "methods": ["GET"], "allow_anonymous": True, "summary": "代理豆瓣电影海报图片"},
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        return [
            {
                "id": "SmartMoviePushServiceTest",
                "name": "智能下载电影资源_惹咪之北",
                # 固定每 30 分钟唤醒，再由 scheduled_run 按当前设置判断。
                # 这样在插件页面修改间隔后立即生效，无需重启 MoviePilot。
                "trigger": CronTrigger.from_crontab("*/30 * * * *", timezone=settings.TZ),
                "func": self.scheduled_run,
            },
            {
                "id": "SmartMoviePushMidnightCleanupTest",
                "name": "发送每日入库统计并清理推荐消息",
                "trigger": CronTrigger.from_crontab("0 0 * * *", timezone=settings.TZ),
                "func": self.midnight_maintenance,
            },
            {
                "id": "SmartMoviePushDailySummaryRetryTest",
                "name": "每日统计失败后补发",
                "trigger": CronTrigger.from_crontab("5 * * * *", timezone=settings.TZ),
                "func": self.send_daily_completion_summary,
            },
            {
                "id": "SmartMoviePushDownloadQueueTest",
                "name": "智能电影推荐顺序下载队列",
                "trigger": CronTrigger.from_crontab("* * * * *", timezone=settings.TZ),
                "func": self.process_download_queue,
            },
            {
                "id": "SmartMoviePushDiskGuardTest",
                "name": "JAV 与 MoviePilot 硬盘空间保护",
                "trigger": IntervalTrigger(seconds=15, timezone=settings.TZ),
                "func": self.disk_guard_tick,
            },
            {
                "id": "SmartMoviePushEmbyVerificationTest",
                "name": "核验本插件电影是否真正进入 Emby",
                "trigger": CronTrigger.from_crontab("*/15 * * * *", timezone=settings.TZ),
                "func": self.verify_emby_ingestion,
            },
            {
                "id": "SmartMoviePushDownloadCompletionTest",
                "name": "核验本插件下载器任务是否真正完成",
                "trigger": CronTrigger.from_crontab("*/5 * * * *", timezone=settings.TZ),
                "func": self.reconcile_download_completions,
            },
            {
                "id": "SmartMoviePushTransferResultTest",
                "name": "核对本插件电影的 MoviePilot 整理结果",
                "trigger": CronTrigger.from_crontab("*/5 * * * *", timezone=settings.TZ),
                "func": self.reconcile_mp_transfer_results,
            },
            {
                "id": f"{self.__class__.__name__}TmdbBackfill",
                "name": "豆瓣片库低速补全 TMDB 映射",
                "trigger": CronTrigger.from_crontab("*/15 * * * *", timezone=settings.TZ),
                "func": self.backfill_douban_tmdb_mappings,
            },
            {
                "id": "SmartMoviePushCatalogEmbySyncTest",
                "name": "同步媒体库入库/删除标记到本地 TMDB 电影库",
                "trigger": CronTrigger.from_crontab("*/10 * * * *", timezone=settings.TZ),
                "func": self.sync_catalog_emby_job,
            },
            {
                "id": "SmartMoviePushCatalogDailySyncTest",
                "name": "每日增量更新本地 TMDB 电影库",
                "trigger": CronTrigger.from_crontab("10 4 * * *", timezone=settings.TZ),
                "func": self.sync_catalog_daily_job,
            },
            {
                "id": "SmartMoviePushCatalogRecentRefreshTest",
                "name": "每周刷新近5年本地TMDB电影库（更新原片与补漏）",
                "trigger": CronTrigger.from_crontab("30 4 * * 0", timezone=settings.TZ),
                "func": self.sync_catalog_recent_job,
            },
            {
                "id": f"{self.__class__.__name__}UnimportedSelfHeal",
                "name": "每日巡检整理超24h未入库影片并自动核查补下",
                "trigger": CronTrigger.from_crontab("30 3 * * *", timezone=settings.TZ),
                "func": self.reconcile_unimported_movies_job,
            },
            {
                "id": "SmartMoviePushQuotaRecoveryCheckTest",
                "name": "检测馒头24h额度恢复并推送TG通知",
                "trigger": CronTrigger.from_crontab("*/10 * * * *", timezone=settings.TZ),
                "func": self.check_pt_quota_recovery_job,
            },
        ]

    def scheduled_run(self):
        now = datetime.now(tz=pytz.timezone(settings.TZ))
        minutes_today = now.hour * 60 + now.minute
        if minutes_today % self._push_interval_minutes != 0:
            return
        if not self._enabled or not self._auto_push:
            self._append_plugin_log("定时任务", "到达计划时间；插件或定时推送已关闭，本轮跳过")
            return
        if self._disk_guard_blocks_new():
            self._append_plugin_log("定时任务", "到达计划时间；硬盘空间保护中，本轮跳过", "warning")
            return
        if time.time() < float(self.get_data(self._pt_cooldown_key) or 0):
            self._append_plugin_log("定时任务", "馒头站点限流冷却中，本轮暂停新增搜索", "warning")
            return
        if self._queue_pause_threshold > 0:
            non_annual_q = sum(item.get("source") != "annual" for item in self._load_download_queue())
            if non_annual_q >= self._queue_pause_threshold:
                self._append_plugin_log(
                    "定时任务",
                    f"等候队列已有 {non_annual_q} 部（达保护上限 {self._queue_pause_threshold} 部），本轮跳过随机搜索以优先消化队列；定时开关保持开启，降至上限以下自动恢复",
                    "warning",
                )
                return
        # 等候项可能因连续无资源而长期留在队列；不能用队列长度阻断整轮
        # 随机扫描，否则即使下载槽位空着，也永远不会寻找新的电影。
        wall_now = time.time()
        used_24h = len([s for s in (self.get_data(self._pt_request_log_key) or [])
                        if isinstance(s, (int, float)) and wall_now - 86400 < s <= wall_now])
        if self._pt_total_daily_limit > 0 and used_24h >= self._pt_total_daily_limit:
            if self._auto_push:
                self._auto_push = False
                try:
                    self.update_config(self._current_config())
                except Exception:
                    pass
            recover_at = self._pt_quota_status()["recover_at"]
            self._mark_pt_limit_paused(used_24h, self._pt_total_daily_limit, recover_at)
            self._append_plugin_log(
                "定时任务",
                f"24 小时站点查询已达上限（{used_24h}/{self._pt_total_daily_limit}），已自动关闭「定时推送」开关（预计 {recover_at or '稍后'} 恢复）",
                "warning",
            )
            return
        self._retire_exhausted_random_queue()
        self._append_plugin_log("定时任务", f"到达计划时间，开始搜索/推送；每轮上限 {self._max_searches} 部")
        self.run_once(limit=self._max_searches, test_mode=False)

    @staticmethod
    def _normalize_push_interval(value: Any) -> int:
        try:
            interval = int(value or 60)
        except (TypeError, ValueError):
            interval = 60
        return max(10, min(interval, 1440))

    def _pt_quota_status(self) -> dict:
        wall_now = time.time()
        attempts = sorted(
            s for s in (self.get_data(self._pt_request_log_key) or [])
            if isinstance(s, (int, float)) and wall_now - 86400 < s <= wall_now
        )
        limit = int(self._pt_total_daily_limit or 0)
        used = len(attempts)
        recover_at = ""
        if limit > 0 and used >= limit:
            # 第 (used - limit) 条最老记录满 24h 滚出窗口时，used 会降到 limit - 1
            release_idx = min(used - limit, len(attempts) - 1)
            recover_ts = attempts[release_idx] + 86400
            recover_at = datetime.fromtimestamp(recover_ts).strftime("%m-%d %H:%M")
        return {"used": used, "limit": limit, "reached": bool(limit > 0 and used >= limit), "recover_at": recover_at}

    def _mark_pt_limit_paused(self, used: int, limit: int, recover_at: str) -> None:
        if not self.get_data(self._pt_limit_paused_key):
            self.save_data(self._pt_limit_paused_key, {
                "paused_at": datetime.now().isoformat(timespec="seconds"),
                "used": used,
                "limit": limit,
                "recover_at": recover_at,
            })
            try:
                self._send_telegram_direct(
                    title="⏸ 馒头 24h 搜索已达上限",
                    text=(
                        f"过去 24 小时已用 {used}/{limit} 次，已自动关闭「定时推送」保护站点额度。\n"
                        f"预计恢复时间：{recover_at or '等待滚动释放'}\n"
                        "额度恢复后插件会自动实测站点、重新开启定时推送并发送恢复通知。"
                    ),
                    userid=self._telegram_target(),
                    disable_web_page_preview=True,
                )
            except Exception:
                pass

    def check_pt_quota_recovery_job(self) -> None:
        """当曾因 24h 上限暂停且当前额度已降回上限以下时，测试馒头接口并发送 TG 恢复通知。"""
        if not self._enabled:
            return
        paused = self.get_data(self._pt_limit_paused_key)
        if not paused:
            return
        qs = self._pt_quota_status()
        if qs["reached"]:
            return
        if time.time() < float(self.get_data(self._pt_cooldown_key) or 0):
            return
        # 找馒头站点发 1 次轻量测试请求确认真正恢复
        apikey = ""
        ua = "MoviePilot"
        try:
            site_oper = SiteOper()
            for sid in (self._site_ids or []):
                obj = site_oper.get(sid)
                if not obj:
                    continue
                domain = str(getattr(obj, "domain", "") or getattr(obj, "url", "") or "").lower()
                if "m-team" in domain:
                    apikey = str(getattr(obj, "apikey", "") or "").strip()
                    ua = str(getattr(obj, "ua", "") or "MoviePilot").strip() or "MoviePilot"
                    break
        except Exception:
            return
        if not apikey:
            self.save_data(self._pt_limit_paused_key, None)
            return
        try:
            resp = RequestUtils(
                headers={"Content-Type": "application/json", "x-api-key": apikey, "User-Agent": ua},
                timeout=15,
            ).post_res(
                "https://api.m-team.cc/api/torrent/search",
                json={"pageNumber": 1, "pageSize": 1, "keyword": "Inception", "mode": "normal"},
            )
            body = resp.json() if resp is not None else {}
            if str(body.get("code")) != "0":
                return
        except Exception:
            return
        # 实测恢复成功：清除暂停标记、自动重新开启定时推送并发送 TG 恢复通知
        self.save_data(self._pt_limit_paused_key, None)
        auto_resumed = False
        if not self._auto_push:
            self._auto_push = True
            auto_resumed = True
            try:
                self.update_config(self._current_config())
            except Exception:
                pass
        msg = (
            f"馒头站点已实测恢复可用（code=0）！\n"
            f"当前 24h 已用：{qs['used']}/{qs['limit']} 次\n"
            + ("已自动重新开启「定时推送」开关，将继续按计划自动搜片。" if auto_resumed else "「定时推送」已处于开启状态，将继续按计划自动搜片。")
        )
        self._append_plugin_log("站点恢复", f"馒头 24h 额度与接口已实测恢复（当前 {qs['used']}/{qs['limit']}），已自动恢复定时推送并推送 TG 通知")
        try:
            self._send_telegram_direct(
                title="✅ 馒头搜索额度已恢复，定时推送已自动开启",
                text=msg,
                userid=self._telegram_target(),
                disable_web_page_preview=True,
            )
        except Exception:
            pass

    @staticmethod
    def _interval_from_cron(value: Any) -> int:
        cron = str(value or "").strip()
        return {
            "*/30 * * * *": 30,
            "0 * * * *": 60,
            "0 */2 * * *": 120,
            "0 */3 * * *": 180,
            "0 */4 * * *": 240,
            "0 */5 * * *": 300,
        }.get(cron, 60)

    @staticmethod
    def _cron_for_interval(interval: int) -> str:
        return {
            30: "*/30 * * * *",
            60: "0 * * * *",
            120: "0 */2 * * *",
            180: "0 */3 * * *",
            240: "0 */4 * * *",
            300: "0 */5 * * *",
        }.get(interval, "0 * * * *")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件（接收下载按钮）"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "auto_push", "label": "启用定时自动推送"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "auto_download", "label": "自动下载（关闭=手动按钮）"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "onlyonce", "label": "立即运行一次"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{
                                "component": "VTextField", "props": {"model": "new_count", "label": "新片热门数量", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{
                                "component": "VTextField", "props": {"model": "recent_count", "label": "近期口碑数量", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{
                                "component": "VTextField", "props": {"model": "classic_count", "label": "经典热门数量", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{
                                "component": "VTextField", "props": {"model": "random_count", "label": "随机发现数量", "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{
                                "component": "VTextField", "props": {"model": "dedupe_days", "label": "推送去重天数", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{
                                "component": "VTextField", "props": {"model": "min_score", "label": "随机最低评分", "type": "number", "step": "0.1"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{
                                "component": "VTextField", "props": {"model": "min_votes", "label": "随机最低投票数", "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                                "component": "VTextField", "props": {"model": "max_active_downloads", "label": "最多同时下载", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                                "component": "VTextField", "props": {"model": "max_searches", "label": "每轮最多查询 M-Team", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                                "component": "VTextField", "props": {"model": "min_seeders", "label": "种子最低做种人数（0=关闭）", "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {"model": "cron", "label": "推送周期", "placeholder": "0 * * * *"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {"model": "limit", "label": "每轮数量", "type": "number"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {"model": "test_limit", "label": "立即运行数量", "type": "number"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {"model": "site_id", "label": "M-Team 站点 ID", "type": "number"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "all_library_enabled",
                                              "label": "随机池覆盖全库（按年份分区轮转）"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {"model": "all_library_start_year",
                                              "label": "全库随机起始年份", "type": "number"},
                                }],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "auto_push": False,
            "auto_download": False,
            "random_download_enabled": False,
            "annual_dispatch_enabled": False,
            "annual_dispatch_count": 5,
            "annual_max_active_downloads": 5,
            "onlyonce": False,
            "cron": "0 * * * *",
            "limit": 20,
            "test_limit": 2,
            "site_id": 1,
            "new_count": 8,
            "recent_count": 4,
            "classic_count": 4,
            "random_count": 4,
            "dedupe_days": 30,
            "min_score": 6.0,
            "min_votes": 100,
            "max_active_downloads": 20,
            "max_searches": 25,
            "pt_daily_limit": 750,
            "min_seeders": 10,
            "all_library_enabled": True,
            "all_library_start_year": 1950,
            "random_probe_limit": 60,
            "telegram_enabled": False,
            "telegram_source": "",
            "telegram_admins_override": "",
            "telegram_chat_id_override": "",
            "disk_guard_enabled": False,
            "disk_guard_path": "/home",
            "disk_guard_threshold_gb": 300,
            "disk_guard_recover_gb": 350,
        }

    def get_page(self) -> Optional[List[dict]]:
        pushed = self._load_recent_pushes()
        cache = self.get_data(self._scan_cache_key)
        cache_count = len(cache) if isinstance(cache, dict) else 0
        suppressed = self._load_suppressed()
        download_queue = self._load_download_queue()
        download_history = self._load_download_history()
        _, active_downloads = self._active_download_counts()

        def stat_card(title: str, value: str, subtitle: str, color: str = "primary") -> dict:
            return {
                "component": "VCard",
                "props": {"variant": "tonal", "color": color, "class": "pa-4 h-100"},
                "content": [
                    {"component": "div", "props": {"class": "text-caption mb-1"}, "text": title},
                    {"component": "div", "props": {"class": "text-h6 font-weight-bold"}, "text": value},
                    {"component": "div", "props": {"class": "text-caption mt-1"}, "text": subtitle},
                ],
            }

        def action_button(text: str, path: str, color: str = "primary") -> dict:
            separator = "&" if "?" in path else "?"
            return {
                "component": "VBtn",
                "props": {"color": color, "variant": "tonal", "class": "mr-2 mb-2"},
                "text": text,
                "events": {"click": {
                    "api": f"plugin/{self.__class__.__name__}/{path}{separator}apikey={settings.API_TOKEN}",
                    "method": "get",
                }},
            }

        return [{
            "component": "VContainer",
            "props": {"fluid": True, "class": "pa-2"},
            "content": [
                {"component": "VAlert", "props": {
                    "type": "info", "variant": "tonal", "class": "mb-4",
                    "title": "智能下载电影资源_惹咪之北",
                    "text": "先完成整轮 TMDB、媒体库和 M-Team 筛选，再一次性集中推送；扫描结果保存在 MoviePilot 自带 SQLite 中。",
                }},
                {"component": "VRow", "props": {"dense": True, "class": "mb-4"}, "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        stat_card("插件状态", "已启用" if self._enabled else "已关闭",
                                  "按钮回调与定时服务", "success" if self._enabled else "error")]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        stat_card("定时推送", "每小时" if self._auto_push else "已暂停",
                                  self._cron, "success" if self._auto_push else "warning")]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        stat_card("下载模式", "自动下载" if self._auto_download else "手动确认",
                                  "自动提交 qB" if self._auto_download else "Telegram 按钮确认",
                                  "warning" if self._auto_download else "primary")]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        stat_card("缓存/不再推送", f"{cache_count} / {len(suppressed)}",
                                  "扫描缓存 / 永久排除") ]},
                ]},
                {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-4"}, "content": [
                    {"component": "div", "props": {"class": "text-h6 mb-3"}, "text": "当前推送设置"},
                    {"component": "VRow", "props": {"dense": True}, "content": [
                        {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{"component": "div", "text": f"新片热门：{self._new_count} 部"}]},
                        {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{"component": "div", "text": f"近期口碑：{self._recent_count} 部"}]},
                        {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{"component": "div", "text": f"经典热门：{self._classic_count} 部"}]},
                        {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{"component": "div", "text": f"随机发现：{self._random_count} 部"}]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{"component": "div", "text": f"每轮上限：{self._limit} 部"}]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{"component": "div", "text": f"最低评分/投票：{self._min_score} / {self._min_votes}"}]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{"component": "div", "text": f"M-Team 站点 ID：{self._site_id}"}]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{"component": "div", "text": f"随机电影上限：{self._max_active_downloads} 部；年度上限：{self._annual_max_active_downloads} 部"}]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [{"component": "div", "text": f"M-Team 查询上限：{self._max_searches} 次/轮"}]},
                    ]},
                ]},
                {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-4"}, "content": [
                    {"component": "div", "props": {"class": "text-h6 mb-3"}, "text": "快捷控制"},
                    {"component": "div", "content": [
                        action_button("暂停定时推送" if self._auto_push else "开启定时推送", "toggle_auto_push",
                                      "warning" if self._auto_push else "success"),
                        action_button("改为手动下载" if self._auto_download else "改为自动下载", "toggle_download_mode",
                                      "warning" if not self._auto_download else "primary"),
                        action_button("立即运行", "run_once", "success"),
                        action_button("清空扫描缓存", "clear_cache", "error"),
                    ]},
                    {"component": "div", "props": {"class": "text-caption text-medium-emphasis mt-2"},
                     "text": "点击操作后重新打开本页即可看到最新状态；详细数字仍可通过齿轮设置修改。"},
                ]},
                {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-4"}, "content": [
                    {"component": "div", "props": {"class": "d-flex align-center justify-space-between mb-3"}, "content": [
                        {"component": "div", "props": {"class": "text-h6"},
                         "text": f"等候下载（{len(download_queue)}） · 正在下载 {active_downloads}/{self._max_active_downloads}"},
                        action_button("批量清空", "clear_queue", "error"),
                    ]},
                    *([{"component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                        "text": "当前没有等候下载的电影；有空位后队列会按顺序自动提交。"}]
                      if not download_queue else [
                        {"component": "VCard", "props": {"variant": "tonal", "class": "pa-3 mb-2"}, "content": [
                            {"component": "div", "props": {"class": "d-flex align-center justify-space-between"}, "content": [
                                {"component": "div", "props": {"class": "font-weight-medium"},
                                 "text": f"{index}. {item.get('title') or ('TMDB ' + str(item.get('tmdb_id')))}"},
                                action_button("删除", f"remove_queue?key={item.get('key', '')}", "error"),
                            ]},
                        ]}
                        for index, item in enumerate(download_queue, 1)
                    ]),
                ]},
                {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-4"}, "content": [
                    {"component": "div", "props": {"class": "d-flex align-center justify-space-between mb-3"}, "content": [
                        {"component": "div", "props": {"class": "text-h6"},
                         "text": f"插件下载记录（{len(download_history)}）"},
                        {"component": "div", "content": [
                            action_button("补录旧记录", "backfill_download_history", "primary"),
                            action_button("清空记录", "clear_download_history", "warning"),
                        ]},
                    ]},
                    *([{"component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                        "text": "目前还没有下载记录。"}]
                      if not download_history else [
                        {"component": "div", "props": {"class": "py-1"},
                         "text": str(item.get("title") or f"TMDB {item.get('tmdb_id')}")}
                        for item in reversed(download_history[-100:])
                    ]),
                ]},
                {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4"}, "content": [
                    {"component": "div", "props": {"class": "d-flex align-center justify-space-between mb-3"}, "content": [
                        {"component": "div", "props": {"class": "text-h6"},
                         "text": f"不再推送列表（{len(suppressed)}）"},
                        action_button("批量清空", "clear_suppressed", "error"),
                    ]},
                    *([
                        {"component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                         "text": "列表为空。Telegram 中点击“不再推送”后，电影会出现在这里。"}
                    ] if not suppressed else [
                        {"component": "VRow", "props": {"dense": True}, "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VCard", "props": {"variant": "tonal", "class": "pa-3"}, "content": [
                                    {"component": "div", "props": {"class": "d-flex align-center justify-space-between"}, "content": [
                                        {"component": "div", "content": [
                                            {"component": "div", "props": {"class": "font-weight-medium"},
                                             "text": str(item.get("title") or f"TMDB {tmdb_id}")},
                                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"},
                                             "text": f"TMDB {tmdb_id} · {item.get('added_at', '')}"},
                                        ]},
                                        action_button("恢复推送", f"remove_suppressed?tmdb_id={tmdb_id}", "success"),
                                    ]},
                                ]},
                            ]},
                        ]}
                        for tmdb_id, item in sorted(
                            suppressed.items(), key=lambda row: str(row[1].get("added_at", "")), reverse=True
                        )
                    ]),
                ]},
            ],
        }]

    @staticmethod
    def _parse_version_tuple(version: str) -> tuple:
        parts = []
        for token in re.findall(r"\d+", str(version or "")):
            try:
                parts.append(int(token))
            except ValueError:
                pass
        return tuple(parts) if parts else (0,)

    def _api_check_update(self) -> dict:
        """查询 GitHub 仓库 package.v2.json 中的最新版本与更新说明。"""
        url = f"{self._plugin_package_url}?t={int(time.time())}"
        try:
            res = RequestUtils(timeout=15, proxies=settings.PROXY).get_res(url)
            if not res or res.status_code != 200:
                status = getattr(res, "status_code", "无响应")
                return {"success": False, "message": f"拉取 GitHub 版本信息失败（HTTP {status}）"}
            pkg = res.json() or {}
        except Exception as err:
            return {"success": False, "message": f"检查 GitHub 更新失败：{type(err).__name__}: {err}"}
        info = pkg.get(self.__class__.__name__) or {}
        latest = str(info.get("version") or "").strip()
        if not latest:
            return {"success": False, "message": "GitHub package.v2.json 中未找到本插件版本信息"}
        current = str(self.plugin_version or "").strip()
        has_update = self._parse_version_tuple(latest) > self._parse_version_tuple(current)
        raw_history = info.get("history") or {}
        history = [{"version": str(k), "note": str(v)} for k, v in list(raw_history.items())[:6]]
        return {
            "success": True,
            "data": {
                "current_version": current,
                "latest_version": latest,
                "has_update": has_update,
                "history": history,
                "repo_url": self._plugin_repo_url,
            },
        }

    def _api_upgrade_plugin(self) -> dict:
        """通过 MoviePilot PluginHelper 从 GitHub 在线升级并重载本插件（兼容 v2/v3）。"""
        try:
            from app.helper.plugin import PluginHelper
            from app.core.plugin import PluginManager
        except Exception as err:
            return {"success": False, "message": f"无法加载 MoviePilot 插件管理器：{err}"}
        helper = PluginHelper()
        ok, msg = False, ""
        try:
            ok, msg = helper.install(
                pid=self.__class__.__name__,
                repo_url=self._plugin_repo_url,
                force_install=True,
            )
        except TypeError:
            try:
                ok, msg = helper.install(
                    pid=self.__class__.__name__,
                    repo_url=self._plugin_repo_url,
                    package_version="v2",
                    force_install=True,
                )
            except Exception as err:
                return {"success": False, "message": f"插件安装调用失败：{err}"}
        except Exception as err:
            return {"success": False, "message": f"从 GitHub 升级失败：{err}"}
        if not ok:
            return {"success": False, "message": f"升级失败：{msg or '请检查网络或代理设置'}"}
        try:
            PluginManager().reload_plugin(self.__class__.__name__)
        except Exception as err:
            logger.warning(f"插件升级后重载提示：{err}")
        self._append_plugin_log("插件升级", f"已从 GitHub 升级到最新版本：{msg or 'OK'}")
        return {
            "success": True,
            "message": "已升级到 GitHub 最新版本并重载插件，请按 Ctrl+Shift+R 刷新页面查看最新版。",
        }

    def _get_catalog_db(self) -> DoubanCatalogDB:
        if self._catalog_db_instance is None:
            db_path = Path(settings.CONFIG_PATH) / "smartmoviepush_douban.db"
            self._catalog_db_instance = DoubanCatalogDB(db_path)
        return self._catalog_db_instance

    @classmethod
    def _normalize_bucket_rules(cls, raw_rules: Any) -> List[Dict[str, Any]]:
        defaults_by_key = {d["key"]: dict(d) for d in cls._default_bucket_rules}
        result: List[Dict[str, Any]] = []
        seen = set()
        if isinstance(raw_rules, list):
            for item in raw_rules:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or "").strip()
                if key not in defaults_by_key or key in seen:
                    continue
                seen.add(key)
                base = defaults_by_key[key]
                try:
                    cnt = max(0, min(100, int(item.get("count", base["count"]))))
                except (TypeError, ValueError):
                    cnt = base["count"]
                try:
                    ms = max(0.0, min(10.0, round(float(item.get("min_score", base["min_score"])), 1)))
                except (TypeError, ValueError):
                    ms = base["min_score"]
                try:
                    mv = max(0, min(10000000, int(item.get("min_votes", base["min_votes"]))))
                except (TypeError, ValueError):
                    mv = base["min_votes"]
                result.append({
                    "key": key,
                    "label": str(item.get("label") or base["label"]),
                    "enabled": bool(item.get("enabled", base["enabled"])),
                    "count": cnt,
                    "min_score": ms,
                    "min_votes": mv,
                    "desc": base["desc"],
                })
        for d in cls._default_bucket_rules:
            if d["key"] not in seen:
                result.append(dict(d))
        return result

    @staticmethod
    def _catalog_row_to_mediainfo(row: Dict[str, Any]) -> MediaInfo:
        tid = row.get("tmdb_id")
        try:
            tid_int = int(tid) if tid else None
        except (TypeError, ValueError):
            tid_int = None
        mi = MediaInfo()
        mi.type = MediaType.MOVIE
        mi.title = str(row.get("title") or "")
        mi.original_title = str(row.get("original_title") or "")
        mi.year = str(row.get("year") or "") if row.get("year") else ""
        mi.release_date = str(row.get("release_date") or "")
        mi.douban_id = str(row.get("douban_id") or "")
        mi.tmdb_id = tid_int
        mi.imdb_id = str(row.get("imdb_id") or "") or None
        mi.vote_average = float(row.get("douban_score") or 0.0)
        mi.vote_count = int(row.get("douban_votes") or 0)
        mi.poster_path = str(row.get("poster_url") or "")
        mi.overview = str(row.get("card_subtitle") or "")
        return mi

    def _resolve_douban_to_mediainfo(self, media: MediaInfo) -> Optional[MediaInfo]:
        """将豆瓣候选精准映射为 TMDB/IMDb MediaInfo（直连 TmdbApi），并回写本地豆瓣库缓存。失败返回 None，不浪费 PT 额度。"""
        if getattr(media, "tmdb_id", None):
            return media
        did = str(getattr(media, "douban_id", "") or "").strip()
        title = str(getattr(media, "title", "") or "").strip()
        year = str(getattr(media, "year", "") or "").strip()
        if not did and not title:
            return None

        db = self._get_catalog_db()
        if did:
            cached = db.get_movie_by_douban_id(did)
            if cached and cached.get("tmdb_id"):
                return self._catalog_row_to_mediainfo(cached)

        resolved: Optional[MediaInfo] = None
        try:
            tmdb_api = TmdbApi()
            # 1) IMDb exact match first when known (never mis-identifies).
            imdb_id = str(getattr(media, "imdb_id", "") or "").strip()
            if not re.match(r"^tt\d+$", imdb_id) and did:
                cached_row = db.get_movie_by_douban_id(did) or {}
                imdb_id = str(cached_row.get("imdb_id") or "").strip()
            if re.match(r"^tt\d+$", imdb_id):
                info = tmdb_api.match_by_imdb_id(imdb_id, MediaType.MOVIE)
                if isinstance(info, dict) and info.get("id"):
                    resolved = MediaInfo(tmdb_info=info)
            # 2) Fall back to title search below when IMDb is unknown/misses.
            hits = [] if resolved is not None else (tmdb_api.search_movies(title, year=year) if year.isdigit() else tmdb_api.search_movies(title, year=""))
            if resolved is None and not hits and year.isdigit():
                hits = tmdb_api.search_movies(title, year="")
            norm_target = _normalize_douban_title(title)
            src_y = int(year) if year.isdigit() else 0
            best_id = None
            for h in (hits or [])[:10]:
                hid = h.get("id")
                if not hid:
                    continue
                hy_str = str(h.get("release_date") or "")[:4]
                hy = int(hy_str) if hy_str.isdigit() else 0
                if src_y > 0 and hy > 0 and abs(src_y - hy) > 2:
                    continue
                ht = _normalize_douban_title(h.get("title") or "")
                hot = _normalize_douban_title(h.get("original_title") or "")
                if norm_target and (ht == norm_target or hot == norm_target):
                    best_id = int(hid)
                    break
                if best_id is None:
                    best_id = int(hid)
            if best_id:
                info = tmdb_api.get_info(mtype=MediaType.MOVIE, tmdbid=best_id)
                if isinstance(info, dict) and info.get("id"):
                    resolved = MediaInfo(tmdb_info=info)
        except Exception as err:
            logger.warning(f"豆瓣映射 TMDB 异常（douban_id={did}, title={title}）：{err}")

        if (not resolved or not getattr(resolved, "tmdb_id", None)) and did:
            # 3) Douban detail original title / aka search: rescues old and
            # obscure films whose Chinese title does not match TMDB.
            try:
                detail = DoubanApi().movie_detail(did) or {}
                names = [str(detail.get("original_title") or "").strip()]
                names += [str(a).strip() for a in (detail.get("aka") or [])]
                tmdb_api = TmdbApi()
                src_y = int(year) if year.isdigit() else 0
                for name in [n for n in names if n]:
                    hits = tmdb_api.search_movies(name, year=year) if year.isdigit() else tmdb_api.search_movies(name, year="")
                    if not hits and year.isdigit():
                        hits = tmdb_api.search_movies(name, year="")
                    norm = _normalize_douban_title(name)
                    for h in (hits or [])[:10]:
                        hy_str = str(h.get("release_date") or "")[:4]
                        hy = int(hy_str) if hy_str.isdigit() else 0
                        if src_y > 0 and hy > 0 and abs(src_y - hy) > 2:
                            continue
                        ht = _normalize_douban_title(h.get("title") or "")
                        hot = _normalize_douban_title(h.get("original_title") or "")
                        if norm and (ht == norm or hot == norm) and h.get("id"):
                            info = tmdb_api.get_info(mtype=MediaType.MOVIE, tmdbid=int(h["id"]))
                            if isinstance(info, dict) and info.get("id"):
                                resolved = MediaInfo(tmdb_info=info)
                            break
                    if resolved is not None:
                        break
            except Exception as err:
                logger.debug(f"豆瓣原名映射兜底异常（douban_id={did}）：{err}")
        if not resolved or not getattr(resolved, "tmdb_id", None):
            return None

        # 年份防误判校验（允许 ±2 年上映差异）
        try:
            src_y = int(year) if year.isdigit() else 0
            res_y = int(str(resolved.year or "0")[:4]) if str(resolved.year or "")[:4].isdigit() else 0
            if src_y > 0 and res_y > 0 and abs(src_y - res_y) > 2:
                logger.info(f"豆瓣映射年份差异过大，跳过：{title}({src_y}) != {resolved.title}({res_y})")
                return None
        except Exception:
            pass

        resolved.douban_id = did or getattr(resolved, "douban_id", None)
        if did:
            try:
                db.update_tmdb_mapping(
                    douban_id=did,
                    tmdb_id=int(resolved.tmdb_id),
                    imdb_id=str(getattr(resolved, "imdb_id", "") or ""),
                    original_title=str(getattr(resolved, "original_title", "") or ""),
                    release_date=str(getattr(resolved, "release_date", "") or ""),
                )
            except Exception as err:
                logger.debug(f"回写豆瓣 TMDB 映射缓存失败：{err}")
        return resolved

    def _candidate_buckets_from_catalog(
        self,
        today,
        scan_history: Optional[dict] = None,
        exclude_ids: Optional[set] = None,
    ) -> Optional[Dict[str, List[MediaInfo]]]:
        """严格按用户配置的豆瓣分组规则从本地豆瓣片库选片（0 次 TMDB 请求，无硬编码保底）。"""
        try:
            db = self._get_catalog_db()
            stats = db.get_stats()
            if stats.get("total", 0) <= 0:
                return None
            cur_year = today.year
            rules = self._normalize_bucket_rules(self._bucket_rules)
            result: Dict[str, List[MediaInfo]] = {}
            picked_douban_ids: set = set()
            for rule in rules:
                key = rule["key"]
                if not rule.get("enabled", True) or int(rule.get("count") or 0) <= 0:
                    result[key] = []
                    continue
                rows = db.pick_candidates(
                    key,
                    limit=max(int(rule["count"]) * 4, 24),
                    min_score=float(rule.get("min_score") or 0.0),
                    min_votes=int(rule.get("min_votes") or 0),
                    start_year=self._all_library_start_year,
                    current_year=cur_year,
                    exclude_tmdb_ids=exclude_ids,
                    exclude_douban_ids=picked_douban_ids,
                )
                for r in rows:
                    picked_douban_ids.add(str(r["douban_id"]))
                result[key] = [self._catalog_row_to_mediainfo(r) for r in rows]
            return result
        except Exception as err:
            logger.warning(f"从本地豆瓣片库选片异常：{err}")
            return None

    def _api_poster_proxy(self, url: str = "") -> Response:
        """代理并本地磁盘缓存豆瓣海报（/config/douban_posters/），二次访问毫秒级本地直出，不卡顿。"""
        from urllib.parse import urlparse
        raw = str(url or "").strip()
        if not raw:
            return Response(status_code=400)
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not (
            host.endswith(".doubanio.com") or host == "doubanio.com" or host.endswith(".tmdb.org")
        ):
            return Response(status_code=403)

        def _detect_ct(data: bytes) -> str:
            if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                return "image/webp"
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                return "image/png"
            return "image/jpeg"

        digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
        cache_dir = Path(settings.CONFIG_PATH) / "douban_posters" / digest[:2]
        cache_file = cache_dir / f"{digest}.img"
        if cache_file.exists():
            try:
                content = cache_file.read_bytes()
                if content:
                    return Response(
                        content=content,
                        media_type=_detect_ct(content),
                        headers={"Cache-Control": "public, max-age=2592000", "X-Poster-Cache": "HIT"},
                    )
            except Exception:
                pass

        try:
            res = RequestUtils(
                timeout=15,
                headers={
                    "Referer": "https://movie.douban.com/",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                },
            ).get_res(raw)
            if res is not None and res.status_code == 200 and res.content:
                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    tmp_file = cache_dir / f"{digest}.tmp"
                    tmp_file.write_bytes(res.content)
                    tmp_file.replace(cache_file)
                except Exception:
                    pass
                ct = (res.headers.get("Content-Type") or _detect_ct(res.content)).split(";")[0].strip()
                return Response(
                    content=res.content,
                    media_type=ct,
                    headers={"Cache-Control": "public, max-age=2592000", "X-Poster-Cache": "MISS"},
                )
        except Exception as err:
            logger.debug(f"豆瓣海报代理失败({raw}): {err}")
        return Response(status_code=404)

    def _run_catalog_sync_worker(
        self,
        mode: str = "years",
        min_score: Optional[float] = None,
        min_votes: Optional[int] = None,
        start_year: Optional[int] = None,
        end_year: Optional[int] = None,
        pages_per_tag: int = 25,
    ) -> None:
        """后台抓取豆瓣榜单 + 按年份全量热门电影入库（1950~今年，支持最低评分与最低评价人数过滤）。"""
        db = self._get_catalog_db()
        api = DoubanApi()
        cur_year = datetime.now().year
        y_start = max(1900, min(cur_year, int(start_year or 1950)))
        y_end = max(y_start, min(cur_year + 1, int(end_year or cur_year)))
        ms = float(min_score) if min_score is not None and float(min_score) > 0 else 0.0
        mv = int(min_votes) if min_votes is not None and int(min_votes) > 0 else 0

        fetched = 0
        upserted = 0

        def _filter_batch(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            out = []
            for m in items:
                if ms > 0 and float(m.get("douban_score") or 0.0) < ms:
                    continue
                if mv > 0 and int(m.get("douban_votes") or 0) < mv:
                    continue
                out.append(m)
            return out

        try:
            tasks: List[Tuple[str, str, Any]] = [
                ("正在热映", "showing", lambda: self._fetch_douban_list(api.movie_showing, max_pages=5)),
                ("豆瓣热门", "hot_gaia", lambda: self._fetch_douban_list(api.movie_hot_gaia, max_pages=18)),
                ("豆瓣 Top250", "top250", lambda: self._fetch_douban_list(api.movie_top250, max_pages=13)),
            ]
            if mode == "quick":
                for sort_code, sort_name in (("U", "近期热度"), ("R", "首映时间")):
                    tasks.append((
                        f"全部电影·{sort_name}",
                        f"recommend_{sort_code}",
                        lambda sc=sort_code: self._fetch_douban_recommend(api, tags="", sort=sc, max_pages=10),
                    ))
            else:
                # 按年份倒序拉取（end_year -> start_year，每年最多 500 部豆瓣热门电影）
                total_y = max(1, y_end - y_start + 1)
                for y_idx, yr in enumerate(range(y_end, y_start - 1, -1), 1):
                    prefix = f"[{y_idx}/{total_y}] {yr} 年 · "
                    tasks.append((
                        f"{yr} 年豆瓣热门",
                        f"year_{yr}",
                        lambda y=yr, pf=prefix: self._fetch_douban_recommend(
                            api,
                            tags=str(y),
                            sort="T",
                            max_pages=max(1, min(25, int(pages_per_tag or 25))),
                            progress_prefix=pf,
                        ),
                    ))

            total_steps = max(1, len(tasks))
            self._catalog_sync_state.update({"total_years": total_steps, "done_years": 0})
            for idx, (label, src_tag, fn) in enumerate(tasks, 1):
                if self._catalog_cancel_event.is_set():
                    self._catalog_sync_state.update({
                        "running": False,
                        "phase": "已取消",
                        "message": f"已手动停止（已抓取 {fetched} 条，符合条件入库 {upserted} 条）",
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                    })
                    return
                self._catalog_sync_state.update({
                    "phase": f"正在同步 {label}",
                    "done_years": idx - 1,
                    "percent": min(98, int((idx - 1) * 100 / total_steps)),
                    "message": f"[{idx}/{total_steps}] 正在拉取 {label}（已抓 {fetched}，符合条件入库 {upserted}）…",
                })
                try:
                    raw_batch = fn()
                    if raw_batch:
                        fetched += len(raw_batch)
                        filtered = _filter_batch(raw_batch) if mode != "quick" else raw_batch
                        if filtered:
                            upserted += db.upsert_movies(filtered, source_tag=src_tag)
                except Exception as err:
                    logger.warning(f"豆瓣片库拉取 {label} 跳过：{err}")
                self._catalog_sync_state.update({
                    "done_years": idx,
                    "fetched": fetched,
                    "upserted": upserted,
                    "percent": min(98, int(idx * 100 / total_steps)),
                })

            db.set_meta("last_sync_at", datetime.now().isoformat(timespec="seconds"))
            self._catalog_sync_state.update({
                "phase": "同步媒体库入库状态",
                "percent": 99,
                "message": "正在同步 Emby/YiYi 媒体库已入库标记…",
            })
            self.sync_catalog_emby_job(force=True)
            stats = db.get_stats()
            self._catalog_sync_state.update({
                "running": False,
                "phase": "已完成",
                "percent": 100,
                "fetched": fetched,
                "upserted": upserted,
                "message": f"豆瓣片库同步完成！当前共 {stats['total']} 部（已入库 {stats['in_emby']} 部，未入库 {stats['not_in_emby']} 部）",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            self._append_plugin_log("豆瓣片库", f"同步完成（{mode} {y_start}-{y_end}）：拉取 {fetched} 条，入库/更新 {upserted} 条，总库 {stats['total']} 部")
        except Exception as err:
            logger.error(f"豆瓣片库同步异常：{err}")
            self._catalog_sync_state.update({
                "running": False,
                "phase": "失败",
                "error": str(err),
                "message": f"豆瓣片库同步异常：{err}",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })

    def _fetch_douban_list(self, method, max_pages: int = 10) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        count = 20
        for p in range(max_pages):
            if self._catalog_cancel_event.is_set():
                break
            res = method(start=p * count, count=count)
            if not isinstance(res, dict):
                break
            items = res.get("subject_collection_items") or res.get("items") or []
            if not items:
                break
            for raw in items:
                parsed = parse_douban_item(raw)
                if parsed:
                    out.append(parsed)
            total = int(res.get("total") or 0)
            if (p + 1) * count >= total or len(items) < count:
                break
            time.sleep(0.25)
        return out

    def _sleep_cancelable(self, seconds: float) -> bool:
        """可被取消信号立即打断的休眠；若已取消返回 True。"""
        end = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < end:
            if self._catalog_cancel_event.is_set():
                return True
            time.sleep(min(0.25, max(0.05, end - time.monotonic())))
        return self._catalog_cancel_event.is_set()

    def _fetch_douban_recommend(
        self,
        api: DoubanApi,
        tags: str = "",
        sort: str = "T",
        max_pages: int = 25,
        default_genre: str = "",
        default_country: str = "",
        min_votes_stop: int = 0,
        progress_prefix: str = "",
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        count = 20
        backoff_steps = (5, 15, 30, 60)
        for p in range(max_pages):
            if self._catalog_cancel_event.is_set():
                break
            res = None
            for attempt in range(len(backoff_steps) + 1):
                if self._catalog_cancel_event.is_set():
                    return out
                try:
                    res = api.movie_recommend(tags=tags, sort=sort, start=p * count, count=count)
                except Exception as err:
                    logger.warning(f"豆瓣 recommend 请求异常（tags={tags}, p={p}）：{err}")
                    res = None
                if isinstance(res, dict) and (res.get("items") is not None or int(res.get("total") or 0) == 0):
                    break
                if attempt < len(backoff_steps):
                    wait_s = backoff_steps[attempt]
                    self._catalog_sync_state["message"] = (
                        f"{progress_prefix}豆瓣短暂限流，等待 {wait_s} 秒后自动重试（第 {attempt + 1}/{len(backoff_steps)} 次）…"
                    )
                    if self._sleep_cancelable(wait_s):
                        return out
            if not isinstance(res, dict):
                logger.warning(f"豆瓣 recommend 多次重试仍无响应（tags={tags}, p={p}），跳过剩余页")
                break
            items = res.get("items") or []
            if not items:
                break
            for raw in items:
                parsed = parse_douban_item(raw, default_genre=default_genre, default_country=default_country)
                if parsed:
                    out.append(parsed)
            if progress_prefix:
                self._catalog_sync_state["message"] = (
                    f"{progress_prefix}第 {p + 1}/{max_pages} 页 · 本年已抓 {len(out)} 部"
                )
            total = int(res.get("total") or 0)
            if (p + 1) * count >= total or len(items) < count:
                break
            if self._sleep_cancelable(0.55):
                break
        return out

    def sync_catalog_emby_job(self, force: bool = False) -> Dict[str, Any]:
        """定时/手动将 Emby(含 YiYi) 现有电影同步到本地豆瓣片库（按 TMDB ID + 片名年份双重匹配）。"""
        snapshot = self._library_snapshot_for_scan(force=force)
        if not snapshot or (not snapshot.get("tmdb_ids") and not snapshot.get("title_years")):
            return {"success": False, "message": "媒体库索引暂不可用"}
        norm_title_years = set()
        for t, y in (snapshot.get("title_years") or set()):
            nt = _normalize_douban_title(t)
            try:
                yi = int(str(y)[:4])
            except (TypeError, ValueError):
                yi = 0
            if nt and yi > 0:
                norm_title_years.add((nt, yi))
        matched, total = self._get_catalog_db().sync_emby_status(
            emby_tmdb_ids=snapshot.get("tmdb_ids") or set(),
            emby_title_years=norm_title_years,
        )
        try:
            pruned_nr = self._prune_ingested_no_resource(snapshot.get("tmdb_ids") or set())
            if pruned_nr:
                self._append_plugin_log("无资源自动清理", f"媒体库核对发现 {pruned_nr} 部已入库，已自动移出无资源列表")
        except Exception:
            pass
        return {
            "success": True,
            "total_emby": len(snapshot.get("tmdb_ids") or set()),
            "matched": matched,
            "marked_in": matched,
            "marked_out": max(0, total - matched),
        }

    def sync_catalog_daily_job(self) -> None:
        """每日增量同步豆瓣正在热映、豆瓣热门与最新热度推荐。"""
        if self._catalog_sync_state.get("running"):
            return
        self._catalog_cancel_event.clear()
        self._catalog_sync_state.update({
            "running": True, "phase": "每日增量同步", "percent": 0, "fetched": 0, "upserted": 0,
            "error": "", "started_at": datetime.now().isoformat(timespec="seconds"), "finished_at": "",
            "message": "正在每日增量同步豆瓣热映与热门片库…",
        })
        self._run_catalog_sync_worker(mode="quick", pages_per_tag=6)

    def sync_catalog_recent_job(self, years: int = 5) -> None:
        """每周定时刷新豆瓣全分类片库（更新评分、评价人数并补漏新片）。"""
        if self._catalog_sync_state.get("running"):
            return
        self._catalog_cancel_event.clear()
        self._catalog_sync_state.update({
            "running": True, "phase": "全分类刷新", "percent": 0, "fetched": 0, "upserted": 0,
            "error": "", "started_at": datetime.now().isoformat(timespec="seconds"), "finished_at": "",
            "message": "正在全分类刷新豆瓣电影片库…",
        })
        self._run_catalog_sync_worker(mode="years", start_year=max(1950, datetime.now().year - int(years or 5) + 1), end_year=datetime.now().year, pages_per_tag=15)

    def _api_catalog_refresh_recent(self, payload: dict) -> dict:
        """手动一键快速同步豆瓣榜单（热映 + 热门 + Top250 + 最新热度）。"""
        with self._catalog_sync_lock:
            if self._catalog_sync_state.get("running"):
                return {"success": False, "message": "已有豆瓣片库同步任务在运行中，请稍候"}
            self._catalog_cancel_event.clear()
            self._catalog_sync_state = {
                "running": True, "phase": "快速同步豆瓣榜单", "current_year": 0, "done_years": 0, "total_years": 5,
                "fetched": 0, "upserted": 0, "percent": 0, "message": "正在同步豆瓣热映、热门、Top250 与最新热度…",
                "error": "", "started_at": datetime.now().isoformat(timespec="seconds"), "finished_at": "",
                "cancel_requested": False, "params": {"mode": "quick"},
            }
            threading.Thread(
                target=self._run_catalog_sync_worker,
                kwargs={"mode": "quick", "pages_per_tag": 8},
                daemon=True,
                name="SmartMoviePushCatalogQuick",
            ).start()
        return {"success": True, "message": "已启动豆瓣榜单快速同步（约 15~30 秒完成）", "data": dict(self._catalog_sync_state)}

    def _annotate_catalog_items_status(self, items: List[Dict[str, Any]]) -> None:
        """为豆瓣片库/年度榜单海报标注实时状态：emby / downloading / queued / no_resource / suppressed / available。"""
        if not items:
            return
        dl_tmdbs, dl_titles = set(), set()
        try:
            _, active_rows = self._active_download_snapshot()
            for r in active_rows or []:
                tid = str(r.get("tmdb_id") or "").strip()
                if tid.isdigit():
                    dl_tmdbs.add(tid)
                t = str(r.get("title") or "").strip().lower()
                if t:
                    dl_titles.add(t)
        except Exception:
            pass

        q_doubans, q_tmdbs = set(), set()
        try:
            for r in self._load_download_queue() or []:
                did = str(r.get("douban_id") or "").strip()
                if did:
                    q_doubans.add(did)
                tid = str(r.get("tmdb_id") or "").strip()
                if tid.isdigit():
                    q_tmdbs.add(tid)
        except Exception:
            pass

        nr_doubans, nr_tmdbs = set(), set()
        try:
            for r in self._load_no_resource() or []:
                did = str(r.get("douban_id") or "").strip()
                if did:
                    nr_doubans.add(did)
                tid = str(r.get("tmdb_id") or "").strip()
                if tid.isdigit():
                    nr_tmdbs.add(tid)
                key = str(r.get("key") or "")
                if key.startswith("tmdb:") and key[5:].isdigit():
                    nr_tmdbs.add(key[5:])
                elif key.startswith("douban:") and key[7:].isdigit():
                    nr_doubans.add(key[7:])
        except Exception:
            pass

        sup_tmdbs = set()
        try:
            for k in (self._load_suppressed() or {}).keys():
                ks = str(k)
                if ks.startswith("tmdb:") and ks[5:].isdigit():
                    sup_tmdbs.add(ks[5:])
        except Exception:
            pass

        for item in items:
            did = str(item.get("douban_id") or "").strip()
            tid = str(item.get("tmdb_id") or "").strip()
            title_l = str(item.get("title") or "").strip().lower()
            if int(item.get("in_emby") or 0) == 1:
                item["live_status"] = "emby"
            elif (tid and tid in dl_tmdbs) or (title_l and title_l in dl_titles):
                item["live_status"] = "downloading"
            elif (did and did in q_doubans) or (tid and tid in q_tmdbs):
                item["live_status"] = "queued"
            elif (did and did in nr_doubans) or (tid and tid in nr_tmdbs):
                item["live_status"] = "no_resource"
            elif tid and tid in sup_tmdbs:
                item["live_status"] = "suppressed"
            else:
                item["live_status"] = "available"

    def _api_catalog_query(self, payload: dict) -> dict:
        db = self._get_catalog_db()
        in_emby_raw = payload.get("in_emby")
        emby_filter = str(payload.get("emby_filter") or "").strip().lower()
        in_emby = None
        only_douban_ids = None
        only_tmdb_ids = None
        if in_emby_raw in (0, 1, "0", "1"):
            in_emby = int(in_emby_raw)
        elif emby_filter == "in_emby":
            in_emby = 1
        elif emby_filter == "not_in_emby":
            in_emby = 0
        elif emby_filter == "no_resource":
            in_emby = 0
            nr_d, nr_t = [], []
            for r in self._load_no_resource() or []:
                did = str(r.get("douban_id") or "").strip()
                if did.isdigit():
                    nr_d.append(did)
                tid = str(r.get("tmdb_id") or "").strip()
                if tid.isdigit():
                    nr_t.append(int(tid))
                key = str(r.get("key") or "")
                if key.startswith("tmdb:") and key[5:].isdigit():
                    nr_t.append(int(key[5:]))
                elif key.startswith("douban:") and key[7:].isdigit():
                    nr_d.append(key[7:])
            only_douban_ids = list(dict.fromkeys(nr_d))
            only_tmdb_ids = list(dict.fromkeys(nr_t))
        country = str(payload.get("country") or "").strip()
        if country.upper() in ("ALL", "全部", "全部地区"):
            country = ""
        genre = str(payload.get("genre") or "").strip()
        if genre.lower() in ("all", "全部", "全部类型"):
            genre = ""
        sort = str(payload.get("sort") or payload.get("sort_by") or "votes_desc").strip()
        kw = str(payload.get("keyword") or payload.get("search") or "").strip()
        data = db.query_movies(
            year=int(payload["year"]) if str(payload.get("year") or "").isdigit() else None,
            year_from=int(payload["year_from"]) if str(payload.get("year_from") or "").isdigit() else None,
            year_to=int(payload["year_to"]) if str(payload.get("year_to") or "").isdigit() else None,
            country=country,
            genre=genre,
            in_emby=in_emby,
            min_score=float(payload["min_score"]) if payload.get("min_score") not in (None, "", "null") else None,
            min_votes=int(payload["min_votes"]) if str(payload.get("min_votes") or "").isdigit() else None,
            source=str(payload.get("source") or "").strip(),
            keyword=kw,
            sort=sort,
            page=int(payload.get("page") or 1),
            page_size=int(payload.get("page_size") or 48),
            only_douban_ids=only_douban_ids,
            only_tmdb_ids=only_tmdb_ids,
        )
        for item in data["items"]:
            item["vote_average"] = item.get("douban_score", 0.0)
            item["vote_count"] = item.get("douban_votes", 0)
            item["origin_country"] = item.get("countries", "")
            item["overview"] = item.get("card_subtitle", "")
            item["poster_path"] = item.get("poster_url", "")
        self._annotate_catalog_items_status(data["items"])
        return {
            "success": True,
            "data": {
                **data,
                "stats": db.get_stats(),
                "countries": [{"title": "全部地区", "value": "ALL"}]
                + [{"title": c, "value": c} for c in DOUBAN_COUNTRIES],
                "genres": [{"title": "全部类型", "value": "all"}]
                + [{"title": g, "value": g} for g in DOUBAN_GENRES],
            },
        }

    def _api_catalog_sync_start(self, payload: dict) -> dict:
        with self._catalog_sync_lock:
            if self._catalog_sync_state.get("running"):
                return {"success": False, "message": "已有豆瓣片库拉取任务正在运行，请等待完成或先取消"}
            def _opt_float(v):
                if v in (None, "", "null"):
                    return None
                f = float(v)
                return f if f > 0 else None
            def _opt_int(v):
                if v in (None, "", "null"):
                    return None
                n = int(v)
                return n if n > 0 else None
            min_score = _opt_float(payload.get("min_score"))
            min_votes = _opt_int(payload.get("min_votes"))
            start_year = _opt_int(payload.get("start_year")) or 1950
            end_year = _opt_int(payload.get("end_year")) or datetime.now().year
            self._catalog_cancel_event.clear()
            self._catalog_sync_state = {
                "running": True, "phase": "正在启动", "current_year": 0, "done_years": 0, "total_years": 0,
                "fetched": 0, "upserted": 0, "percent": 0,
                "message": f"任务已启动，正在按年份拉取 {start_year}~{end_year} 豆瓣热门片库…",
                "error": "", "started_at": datetime.now().isoformat(timespec="seconds"), "finished_at": "",
                "cancel_requested": False,
                "params": {"mode": "years", "min_score": min_score, "min_votes": min_votes, "start_year": start_year, "end_year": end_year},
            }
            threading.Thread(
                target=self._run_catalog_sync_worker,
                kwargs={
                    "mode": "years",
                    "min_score": min_score,
                    "min_votes": min_votes,
                    "start_year": start_year,
                    "end_year": end_year,
                    "pages_per_tag": 25,
                },
                daemon=True,
                name="SmartMoviePushCatalogSync",
            ).start()
        return {"success": True, "message": f"已启动 {start_year}~{end_year} 豆瓣全量片库拉取任务", "data": dict(self._catalog_sync_state)}

    def _api_catalog_sync_cancel(self) -> dict:
        if not self._catalog_sync_state.get("running"):
            return {"success": True, "message": "当前没有运行中的拉取任务", "data": dict(self._catalog_sync_state)}
        self._catalog_cancel_event.set()
        self._catalog_sync_state["cancel_requested"] = True
        self._catalog_sync_state["message"] = "正在安全停止拉取任务（已入库数据会保留）…"
        return {"success": True, "message": "已发送取消信号，将在当前页结束后停止", "data": dict(self._catalog_sync_state)}

    def _api_catalog_sync_status(self) -> dict:
        return {
            "success": True,
            "data": {
                "stats": self._get_catalog_db().get_stats(),
                "sync_state": dict(self._catalog_sync_state),
            },
        }

    def _api_catalog_sync_emby(self) -> dict:
        res = self.sync_catalog_emby_job(force=True)
        if not res.get("success"):
            return res
        return {
            "success": True,
            "message": f"媒体库实时同步完成：Emby 共 {res['total_emby']} 部，豆瓣片库已匹配入库 {res['matched']} 部",
            "data": {"stats": self._get_catalog_db().get_stats(), **res},
        }

    def _api_catalog_backup(self) -> dict:
        try:
            backup_dir = str(Path(settings.CONFIG_PATH) / "backups")
            dst = self._get_catalog_db().backup_to(backup_dir)
            size_mb = round(os.path.getsize(dst) / (1024 * 1024), 2) if os.path.exists(dst) else 0
            return {
                "success": True,
                "message": f"豆瓣片库备份成功：{dst}（{size_mb} MB）",
                "data": {"backup": {"path": dst, "size_mb": size_mb}, "stats": self._get_catalog_db().get_stats()},
            }
        except Exception as err:
            return {"success": False, "message": f"备份失败：{err}"}

    def _api_catalog_prune(self, payload: dict) -> dict:
        if self._catalog_sync_state.get("running"):
            return {"success": False, "message": "当前有拉取任务正在运行，请先取消后再清理"}
        def _opt_float(v):
            if v in (None, "", "null"):
                return None
            f = float(v)
            return f if f > 0 else None
        def _opt_int(v):
            if v in (None, "", "null"):
                return None
            n = int(v)
            return n if n > 0 else None
        try:
            min_score = _opt_float(payload.get("min_score"))
            min_votes = _opt_int(payload.get("min_votes"))
        except (TypeError, ValueError):
            return {"success": False, "message": "评分或评价人数格式不正确"}
        if min_score is None and min_votes is None:
            return {"success": False, "message": "请至少填写「删除低于豆瓣分」或「删除低于评价人数」中的一项"}
        keep_in_emby = bool(payload.get("keep_in_emby", True))
        deleted = self._get_catalog_db().prune_movies(
            min_score=min_score,
            min_votes=min_votes,
            keep_in_emby=keep_in_emby,
        )
        stats = self._get_catalog_db().get_stats()
        cond_desc = []
        if min_score is not None:
            cond_desc.append(f"豆瓣分<{min_score}")
        if min_votes is not None:
            cond_desc.append(f"评价人数<{min_votes}")
        self._append_plugin_log("豆瓣片库", f"按条件清理({' 或 '.join(cond_desc)}，{'保留已入库' if keep_in_emby else '含已入库'})：删除 {deleted} 部，剩余 {stats['total']} 部")
        return {
            "success": True,
            "message": f"清理完成：已删除 {deleted} 部，当前片库剩余 {stats['total']} 部",
            "data": {"deleted": deleted, "stats": stats},
        }

    def _api_catalog_clear(self) -> dict:
        if self._catalog_sync_state.get("running"):
            return {"success": False, "message": "当前有拉取任务正在运行，请先取消后再清空"}
        deleted = self._get_catalog_db().clear_all()
        stats = self._get_catalog_db().get_stats()
        self._append_plugin_log("豆瓣片库", f"手动清空本地豆瓣片库：已移除全部 {deleted} 部影片")
        return {
            "success": True,
            "message": f"已清空本地豆瓣片库（共移除 {deleted} 部影片），可重新按新条件拉取",
            "data": {"deleted": deleted, "stats": stats},
        }

    def _api_catalog_refresh_years(self, payload: dict) -> dict:
        """更新近 N 年（1~80）豆瓣片库并补漏（更新评分/评价人数并补进新片或遗漏片）。"""
        with self._catalog_sync_lock:
            if self._catalog_sync_state.get("running"):
                return {"success": False, "message": "已有豆瓣片库同步任务在运行中，请稍候"}
            try:
                years = max(1, min(80, int(payload.get("years") or 2)))
            except (TypeError, ValueError):
                years = 2
            cur_year = datetime.now().year
            start_year = max(1950, cur_year - years + 1)
            self._catalog_cancel_event.clear()
            self._catalog_sync_state = {
                "running": True, "phase": f"更新近 {years} 年并补漏", "current_year": 0, "done_years": 0, "total_years": years + 3,
                "fetched": 0, "upserted": 0, "percent": 0,
                "message": f"正在更新 {start_year}~{cur_year} 豆瓣片库（更新评分/人数并补漏）…",
                "error": "", "started_at": datetime.now().isoformat(timespec="seconds"), "finished_at": "",
                "cancel_requested": False,
                "params": {"mode": "recent", "years": years, "start_year": start_year, "end_year": cur_year},
            }
            threading.Thread(
                target=self._run_catalog_sync_worker,
                kwargs={
                    "mode": "recent",
                    "min_score": None,
                    "min_votes": None,
                    "start_year": start_year,
                    "end_year": cur_year,
                    "pages_per_tag": 25,
                },
                daemon=True,
                name="SmartMoviePushCatalogRecent",
            ).start()
        return {"success": True, "message": f"已启动近 {years} 年（{start_year}~{cur_year}）豆瓣片库更新与补漏", "data": dict(self._catalog_sync_state)}

    def _api_catalog_annual_charts(self, payload: dict) -> dict:
        """查询豆瓣年度电影榜单（支持单年或年份区间）。"""
        cur_year = datetime.now().year
        try:
            year_from = int(payload.get("year_from") or cur_year - 1)
        except (TypeError, ValueError):
            year_from = cur_year - 1
        try:
            year_to = int(payload.get("year_to") or year_from)
        except (TypeError, ValueError):
            year_to = year_from
        if year_from > year_to:
            year_from, year_to = year_to, year_from
        try:
            top_n = max(10, min(1000, int(payload.get("top_n") or 50)))
        except (TypeError, ValueError):
            top_n = 20
        try:
            min_votes = max(0, int(payload.get("min_votes") if payload.get("min_votes") not in (None, "") else 5000))
        except (TypeError, ValueError):
            min_votes = 5000
        sort = str(payload.get("sort") or "score_desc").strip()
        unowned_only = bool(payload.get("unowned_only", False))
        country = str(payload.get("country") or "").strip()
        if country.upper() in ("ALL", "全部", "全部地区"):
            country = ""
        genre = str(payload.get("genre") or "").strip()
        if genre.lower() in ("all", "全部", "全部类型"):
            genre = ""
        apply_excluded = bool(payload.get("apply_excluded_countries", True))
        excluded = list(self._excluded_countries or []) if apply_excluded else []
        data = self._get_catalog_db().query_annual_charts(
            year_from=year_from,
            year_to=year_to,
            top_n=top_n,
            sort=sort,
            min_votes=min_votes,
            unowned_only=unowned_only,
            country=country,
            genre=genre,
            excluded_countries=excluded,
        )
        all_chart_items: List[Dict[str, Any]] = []
        for grp in data.get("years") or []:
            all_chart_items.extend(grp.get("items") or [])
        self._annotate_catalog_items_status(all_chart_items)
        data["countries"] = [{"title": "全部地区", "value": "ALL"}] + [{"title": c, "value": c} for c in DOUBAN_COUNTRIES]
        data["genres"] = [{"title": "全部类型", "value": "all"}] + [{"title": g, "value": g} for g in DOUBAN_GENRES]
        data["excluded_countries"] = excluded
        return {"success": True, "data": data}

    def _load_catalog_push_history(self) -> List[Dict[str, Any]]:
        rows = self.get_data(self._catalog_push_history_key)
        return [dict(r,status="interrupted") if r.get("status")=="running" and not r.get("durable") else r
                for r in rows if isinstance(r,dict)] if isinstance(rows,list) else []

    # Codex / SmartMoviePush annual-1 · 2026-12-20 · /opt/smartmoviepush-local/annual-1
    # Host uses SQLite. Jobs, queue and progress live in the same plugindata transaction.
    def _annual_db(self):
        return sqlite3.connect((Path(settings.CONFIG_PATH)/"user.db").resolve().as_uri()+"?mode=rw",
                               uri=True, timeout=10)

    @staticmethod
    def _annual_read(c, key, default):
        row = c.execute("SELECT value FROM plugindata WHERE plugin_id=? AND key=?",
                        ("SmartMoviePush", key)).fetchone()
        if not row:
            return default
        value = json.loads(row[0])
        if not isinstance(value,type(default)):
            raise ValueError("unexpected plugin data type")
        return value

    @staticmethod
    def _annual_write(c, key, value):
        c.execute("INSERT INTO plugindata(plugin_id,key,value) VALUES (?,?,?) "
                  "ON CONFLICT(plugin_id,key) DO UPDATE SET value=excluded.value",
                  ("SmartMoviePush",key,json.dumps(value,ensure_ascii=False)))

    def _annual_rows(self, keys):
        uri=(Path(settings.CONFIG_PATH)/"smartmoviepush_douban.db").resolve().as_uri()+"?mode=ro"
        result={}
        with closing(sqlite3.connect(uri,uri=True,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            for col, prefix in (("douban_id","d"),("tmdb_id","t")):
                ids=[k[1:] for k in keys if k.startswith(prefix)]
                for start in range(0,len(ids),400):
                    part=ids[start:start+400]
                    sql="select * from douban_movies where "+col+" in ("+",".join("?"*len(part))+")"
                    for r in db.execute(sql,part):
                        result.setdefault(prefix+str(r[col]),dict(r))
        return result

    def _annual_submit(self, keys, meta, priority, parent="", fixed=""):
        keys=list(dict.fromkeys(keys))
        if not keys:
            return {"success":False,"message":"请先勾选至少一部电影"}
        rid=fixed or secrets.token_hex(6)
        ident=hashlib.sha256(json.dumps([keys,priority]).encode()).hexdigest()
        rec={k:meta.get(k) for k in ("year_from","year_to","top_n","min_votes","sort","unowned_only")}
        rec.update(id=rid,source_label=meta.get("source_label") or "豆瓣片库",priority=priority,
                   pushed_at=datetime.now().isoformat(timespec="seconds"),selected_count=len(keys),
                   added_count=0,skipped_dup=0,skipped_emby=0,skipped_no_resource=0,failed_map=0,
                   status="running",durable=True,parent=parent,fingerprint=ident,processed=0,staged=0)
        job=dict(todo=keys,ready=[],failed=[],prepared=False,seen=[])
        with closing(self._annual_db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            hist=self._annual_read(c,self._catalog_push_history_key,[])
            if fixed and self._annual_read(c,"annual_job_"+fixed,{}):
                raise ValueError("existing recovery")
            if any(h.get("fingerprint")==ident and h.get("status")=="running" for h in hist):
                return {"success":True,"message":"此清单已保存，正在处理"}
            if parent:
                old=next(h for h in hist if h["id"]==parent)
                if old.get("followup"):
                    return {"success":False,"message":"已生成后续批次"}
                old["followup"]=rid
            self._annual_write(c,"annual_job_"+rid,job)
            self._annual_write(c,self._catalog_push_history_key,[rec]+hist)
        return {"success":True,"message":f"已保存 {len(keys)} 部，后台独立入队，可重启续推",
                "data":{"queued_async":True,"pending":len(keys),"id":rid}}

    def _api_catalog_queue_movies(self,payload:dict)->dict:
        keys=[p+str(i).strip() for p,k in (("d","douban_ids"),("t","tmdb_ids"))
              for i in payload.get(k) or [] if str(i).strip().isdigit()]
        return self._annual_submit(keys,payload.get("push_meta") or {},bool(payload.get("priority")))

    def _annual_control(self,payload,action):
        rid=str(payload.get("record_id") or "")
        with closing(self._annual_db()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            hist=self._annual_read(c,self._catalog_push_history_key,[])
            keep=[]
            retry=None
            for h in hist:
                if action!="clear" and h.get("id")!=rid:
                    keep.append(h)
                    continue
                if action=="resume":
                    keep.append(h)
                    if not h.get("durable"):
                        continue
                    if h["status"]=="done":
                        retry=(self._annual_read(c,"annual_job_"+rid,{})["failed"],h)
                    else:
                        h.update(status="running",error="")
                    continue
                if h.get("durable") and h["status"]!="done":
                    keep.append(h)
                else:
                    c.execute("DELETE FROM plugindata WHERE plugin_id=? AND key=?",
                              ("SmartMoviePush","annual_job_"+h["id"]))
            self._annual_write(c,self._catalog_push_history_key,keep)
        if retry:
            ids,h=retry
            return self._annual_submit(ids,dict(h,source_label="映射重试"),h["priority"],rid)
        return {"success":True,"message":"已更新，未完成的持久任务会保留"}

    def _annual_step(self, h, job, stop):
        rid=h["id"]
        todo,ready=job["todo"],job["ready"]
        if not job["prepared"]:
            rows=self._annual_rows(todo)
            job["todo"]=todo=sorted(todo,key=lambda k:not bool(rows.get(k,{}).get("tmdb_id")))
            job["prepared"]=True
        start=time.monotonic()
        batch=todo[:160]
        rows=self._annual_rows(batch)
        for key in batch:
            if stop.is_set():
                return
            row=rows.get(key)
            if row and row.get("in_emby"):
                h["skipped_emby"]+=1
            else:
                try:
                    mi=self._resolve_douban_to_mediainfo(self._catalog_row_to_mediainfo(row)) if row else None
                    tid=int(mi.tmdb_id) if mi and mi.tmdb_id else 0
                except Exception:
                    tid=0
                if tid:
                    ready.append([key,tid])
                else:
                    job["failed"].append(key)
                    h["failed_map"]+=1
            del todo[0]
            if time.monotonic()-start>=3:
                break
        if stop.is_set():
            return
        # No downloader, site or metadata requests inside the queue write lock.
        selected=ready[:300]
        if selected:
            mapped=self._annual_rows([k for k,t in selected])
            scope=self._scan_scope()
            blocked={str(x.get("tmdb_id")) for x in self.get_data(self._search_misses_key) or []
                     if isinstance(x,dict) and miss_policy.is_blocked(x,scope)}
        locked=bool(selected) and self._queue_lock.acquire(timeout=0.3)
        try:
            with closing(self._annual_db()) as c,c:
                c.execute("BEGIN IMMEDIATE")
                hist=self._annual_read(c,self._catalog_push_history_key,[])
                live=next((x for x in hist if x["id"]==rid),None)
                if not live or live["status"]!="running" or stop.is_set():
                    return
                if locked:
                    queue=self._annual_read(c,self._download_queue_key,[])
                    seen={str(q.get("tmdb_id")) for q in queue}.union(job.get("seen",[]))
                    entries=[]
                    stamp=datetime.now().isoformat(timespec="seconds")
                    for key,tid in selected:
                        r=mapped.get(key)
                        if not r:
                            job["failed"].append(key)
                            h["failed_map"]+=1
                        elif r.get("in_emby"):
                            h["skipped_emby"]+=1
                        elif str(tid) in seen:
                            h["skipped_dup"]+=1
                        elif str(tid) in blocked:
                            h["skipped_no_resource"]+=1
                        else:
                            seen.add(str(tid))
                            entries.append(dict(key=f"catalog:{tid}",tmdb_id=tid,douban_id=str(r["douban_id"]),
                                title=r.get("title") or f"TMDB {tid}",year=str(r.get("year") or ""),
                                poster=r.get("poster_url") or "",source="catalog",priority=h["priority"],
                                status="queued",added_at=stamp,created_at=stamp,attempts=0,resource_misses=0,
                                annual_batch=rid))
                        job.setdefault("seen",[]).append(str(tid))
                    if entries:
                        pos=len(queue)
                        if h["priority"]:
                            pos=max((i+1 for i,q in enumerate(queue) if q.get("annual_batch")==rid),default=0)
                        queue[pos:pos]=entries
                        self._annual_write(c,self._download_queue_key,queue)
                        h["added_count"]+=len(entries)
                    del ready[:len(selected)]
                h.update(processed=h["selected_count"]-len(todo)-len(ready),staged=len(ready),
                         status="running" if todo or ready else "done",error="",
                         checkpoint=datetime.now().isoformat(timespec="seconds"))
                if h["status"]=="done":
                    job.pop("seen",None)
                if h["processed"]!=sum(h[k] for k in ("added_count","skipped_dup","skipped_emby","skipped_no_resource","failed_map")):
                    raise ValueError("annual progress")
                live.update(h)
                self._annual_write(c,"annual_job_"+rid,job)
                self._annual_write(c,self._catalog_push_history_key,hist)
        finally:
            if locked:
                self._queue_lock.release()

    def _annual_loop(self,stop):
        import fcntl
        logger.info("SmartMoviePush annual-1 / Codex 持久推送已启动")
        delay=1
        with open(Path(settings.CONFIG_PATH)/".smartmoviepush-annual.lock","a") as fd:
            while not stop.wait(delay):
                delay=2
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    with closing(self._annual_db()) as c:
                        jobs=[h for h in self._annual_read(c,self._catalog_push_history_key,[])
                              if h.get("durable") and h.get("status")=="running"]
                    for h in jobs:
                        if stop.is_set():return
                        rid=h["id"]
                        try:
                            with closing(self._annual_db()) as c:
                                job=self._annual_read(c,"annual_job_"+rid,{})
                            self._annual_step(h,job,stop)
                            delay=0.25 if job["todo"] or not job["ready"] else 1
                        except sqlite3.OperationalError:
                            raise
                        except Exception as exc:
                            logger.exception(f"年度榜 {rid} 暂停，已保存进度")
                            with closing(self._annual_db()) as c,c:
                                c.execute("BEGIN IMMEDIATE")
                                history=self._annual_read(c,self._catalog_push_history_key,[])
                                for old in history:
                                    if old.get("id")==rid:
                                        old.update(status="paused",error=type(exc).__name__)
                                self._annual_write(c,self._catalog_push_history_key,history)
                except Exception:
                    logger.exception("年度榜处理暂缓，10 秒后重试")
                    delay=10
                finally:
                    fcntl.flock(fd,fcntl.LOCK_UN)


    def _api_catalog_suppress_movie(self, payload: dict) -> dict:
        did = str(payload.get("douban_id") or "").strip()
        tid_raw = str(payload.get("tmdb_id") or "").strip()
        db = self._get_catalog_db()
        row = db.get_movie_by_douban_id(did) if did else (db.get_movie_by_tmdb_id(int(tid_raw)) if tid_raw.isdigit() else None)
        tid = int(tid_raw) if tid_raw.isdigit() else (int(row["tmdb_id"]) if row and row.get("tmdb_id") else 0)
        if not tid and row:
            mi = self._resolve_douban_to_mediainfo(self._catalog_row_to_mediainfo(row))
            if mi and mi.tmdb_id:
                tid = int(mi.tmdb_id)
        if not tid:
            return {"success": False, "message": "该豆瓣影片暂未映射到 TMDB ID，无法加入不再推送列表"}
        title = str(payload.get("title") or (row.get("title") if row else "") or f"TMDB {tid}")
        year = str(payload.get("year") or (row.get("year") if row else "") or "")
        suppressed = self._load_suppressed()
        suppressed[str(tid)] = {
            "tmdb_id": tid,
            "douban_id": did or (str(row.get("douban_id") or "") if row else ""),
            "title": title,
            "year": year,
            "suppressed_at": datetime.now().isoformat(timespec="seconds"),
            "reason": "豆瓣片库海报墙手动排除",
        }
        self.save_data(self._suppressed_key, suppressed)
        return {"success": True, "message": f"已将《{title}》加入不再推送列表"}

    def _api_toggle_auto_push(self) -> dict:
        self._auto_push = not self._auto_push
        self.update_config(self._current_config())
        return {"success": True, "message": f"定时推送已{'开启' if self._auto_push else '暂停'}"}

    def _api_toggle_download_mode(self) -> dict:
        self._auto_download = not self._auto_download
        self.update_config(self._current_config())
        return {"success": True, "message": f"已切换为{'自动' if self._auto_download else '手动'}下载"}

    def _api_run_once(self) -> dict:
        self._append_plugin_log("手动操作", f"点击立即运行；目标 {self._test_limit} 部，模式：{'自动下载' if self._auto_download else '手动推送'}")
        if self._running_lock.locked():
            self._append_plugin_log("手动操作", "已有扫描任务正在运行，本次点击没有启动第二轮", "warning")
            return {"success": False, "message": "任务正在运行中"}
        if self._disk_guard_blocks_new():
            self._append_plugin_log("手动操作", "硬盘空间保护中，本次点击未执行", "warning")
            return {"success": False, "message": "硬盘空间保护中：立即运行、推荐推送和新增下载均已暂停；旧下载继续"}
        if self._auto_download:
            blocked_message = ""
            _, active = self._active_download_counts()
            if active >= self._max_active_downloads:
                blocked_message = (
                    f"正在下载任务已满：{active}/{self._max_active_downloads}。"
                )
            if blocked_message:
                self._append_plugin_log("手动操作", f"前置拦截：{blocked_message}；未扫描、未下载", "warning")
                text = (
                    f"{blocked_message}\n"
                    "本次立即运行已取消：没有扫描、没有推送，也没有加入等候下载。\n"
                    "请等待下载出现空位或硬盘空间恢复后再运行。"
                )
                source, result = self._send_telegram_direct(
                    title="❌ 电影推荐立即运行失败",
                    text=text,
                    userid=self._telegram_target(),
                    disable_web_page_preview=True,
                )
                if not source or not result:
                    self._report_error("Telegram", "电影推荐立即运行失败通知未送达 Telegram，请检查机器人和目标频道权限", notify=False)
                logger.warning(f"立即运行前置保护拦截：{blocked_message}")
                return {"success": False, "message": blocked_message}
        threading.Thread(target=self.run_once,
                         kwargs={"limit": self._test_limit, "test_mode": True},
                         daemon=True).start()
        self._append_plugin_log("手动操作", "扫描线程已启动；先完成筛选，再批量提交及推送")
        return {
            "success": True,
            "message": f"已开始独立运行 {self._test_limit} 部，将按当前下载模式真实执行",
        }

    def _api_clear_cache(self) -> dict:
        self.save_data(self._scan_cache_key, {})
        return {"success": True, "message": "扫描缓存已清空"}

    def _api_remove_suppressed(self, tmdb_id: str = "") -> dict:
        suppressed = self._load_suppressed()
        item = suppressed.pop(str(tmdb_id), None)
        self.save_data(self._suppressed_key, suppressed)
        return {"success": bool(item), "message": "已恢复推送" if item else "电影不在排除列表中"}

    def _api_clear_suppressed(self) -> dict:
        count = len(self._load_suppressed())
        self.save_data(self._suppressed_key, {})
        return {"success": True, "message": f"已清空 {count} 部不再推送电影"}

    def _api_remove_queue(self, key: str = "") -> dict:
        with self._queue_lock:
            queue = self._load_download_queue()
            retained = [item for item in queue if str(item.get("key")) != str(key)]
            removed = len(queue) - len(retained)
            self.save_data(self._download_queue_key, retained)
        return {"success": bool(removed), "message": "已删除等候任务" if removed else "任务已不存在"}

    def _api_clear_queue(self, source: str = "all") -> dict:
        if source not in {"all", "annual", "non_annual"}:
            return {"success": False, "message": "未知的等候队列来源"}
        with self._queue_lock:
            queue = self._load_download_queue()
            retained = ([item for item in queue if item.get("source") != "annual"]
                        if source == "annual" else
                        [item for item in queue if item.get("source") == "annual"]
                        if source == "non_annual" else [])
            count = len(queue) - len(retained)
            self.save_data(self._download_queue_key, retained)
        return {"success": True, "message": f"已清空 {count} 部等候下载电影"}

    def _api_remove_no_resource(self, keys: Any) -> dict:
        selected = {str(key) for key in keys} if isinstance(keys, list) else set()
        if not selected:
            return {"success": False, "message": "请先选择无资源电影"}
        with self._queue_lock:
            items = self._load_no_resource()
            removed_ids = {str(item.get("tmdb_id")) for item in items if str(item.get("key")) in selected and item.get("tmdb_id")}
            retained = [item for item in items if str(item.get("key")) not in selected]
            self.save_data(self._no_resource_key, retained)
            if removed_ids:
                misses = [m for m in (self.get_data(self._search_misses_key) or []) if not (isinstance(m, dict) and str(m.get("tmdb_id")) in removed_ids)]
                self.save_data(self._search_misses_key, misses)
        return {"success": True, "message": f"已从无资源列表移除 {len(items) - len(retained)} 部"}

    def _api_recheck_no_resource(self, keys: Any, source: str = "all", bypass_subtitle: bool = False) -> dict:
        if not self._enabled:
            return {"success": False, "message": "请先启用插件"}
        if source not in {"all", "annual", "non_annual"}:
            return {"success": False, "message": "未知的电影来源"}
        selected = {str(key) for key in keys} if isinstance(keys, list) else None
        if selected is not None and not selected:
            return {"success": False, "message": "请先选择无资源电影"}
        items = [item for item in self._load_no_resource()
                 if (selected is None or str(item.get("key")) in selected)
                 and (source == "all" or (item.get("source") == "annual") == (source == "annual"))]
        if not items:
            return {"success": False, "message": "所选电影已不在无资源列表"}
        if not self._resource_recheck_lock.acquire(blocking=False):
            return {"success": False, "message": "已有无资源重查正在运行，请稍后查看进度"}
        job = {"running": True, "total": len(items), "done": 0, "found": 0,
               "still_missing": 0, "skipped": 0, "message": "正在逐部搜索站点资源",
               "started_at": datetime.now().isoformat(timespec="seconds")}
        self.save_data(self._resource_recheck_key, job)
        try:
            threading.Thread(target=self._recheck_no_resource_worker,
                             args=(items, job, bypass_subtitle), daemon=True).start()
        except Exception:
            self._resource_recheck_lock.release()
            raise
        return {"success": True, "message": f"已开始后台重查 {len(items)} 部；找到资源后自动加入原来源的等候下载队列"}

    def _recheck_no_resource_worker(self, items: List[dict], job: dict, bypass_subtitle: bool = False) -> None:
        try:
            for item in items:
                key = str(item.get("key") or "")
                if not any(str(row.get("key")) == key for row in self._load_no_resource()):
                    job["skipped"] += 1
                    job["done"] += 1
                    continue
                try:
                    outcome = self._search_with_policy(
                        SimpleNamespace(tmdb_id=int(item["tmdb_id"]),
                                        title=str(item.get("title") or ""),
                                        title_year=str(item.get("title") or ""),
                                        year=str(item.get("year") or ""),
                                        release_date=str(item.get("release_date") or "")),
                        purpose="random", bypass_subtitle=bypass_subtitle)
                    results = outcome.contexts
                    if not results:
                        with self._queue_lock:
                            no_resource, _ = self._enrich_no_resource_items(self._load_no_resource(), fetch_tmdb=False)
                            for row in no_resource:
                                if str(row.get("key")) == key:
                                    row["last_resource_check"] = datetime.now().isoformat(timespec="seconds")
                                    row["last_error"] = outcome.detail or "所选站点中没有符合规则的资源"
                            self.save_data(self._no_resource_key, no_resource)
                        job["still_missing"] += 1
                    else:
                        with self._queue_lock:
                            no_resource = self._load_no_resource()
                            current = next((row for row in no_resource if str(row.get("key")) == key), None)
                            if current:
                                movie_id = str(current.get("tmdb_id") or "")
                                existing = any(str(row.get("tmdb_id")) == movie_id
                                               for row in self._load_download_queue())
                                submitted = any(str(row.get("tmdb_id")) == movie_id
                                                and row.get("status") != "identity_conflict"
                                                for row in self._load_stats_history())
                                active = movie_id in self._mp_active_movie_ids(DownloadChain().downloading() or [])
                                library = self._library_snapshot_for_scan(force=True)
                                if not library:
                                    raise PTSearchUnavailable("Emby 目录暂不可核对，不能安全重新入队")
                                in_library = movie_id in library["tmdb_ids"]
                                self.save_data(self._no_resource_key,
                                               [row for row in no_resource if str(row.get("key")) != key])
                                self._clear_search_miss(movie_id)
                                if not (existing or submitted or active or in_library):
                                    best_ctx = results[0]
                                    media_obj = best_ctx.media_info or SimpleNamespace(
                                        tmdb_id=int(current["tmdb_id"]),
                                        title=str(current.get("title") or ""),
                                        title_year=str(current.get("title") or ""),
                                    )
                                    handled, submitted_now = self._auto_download_movie(
                                        media_obj, best_ctx,
                                        force_queue=False,
                                        allow_queue=True,
                                        source="annual" if current.get("source") == "annual" else "random",
                                        alternatives=results[1:5],
                                    )
                                    if handled:
                                        job["found"] += 1
                                        self._append_plugin_log(
                                            "年度下载" if current.get("source") == "annual" else "资源重查",
                                            f"{current.get('title')} 找到资源，{'已立即提交下载' if submitted_now else '已加入等候下载'}",
                                        )
                                    else:
                                        job["skipped"] += 1
                                else:
                                    job["skipped"] += 1
                    job["done"] += 1
                    job["message"] = f"已处理 {job['done']}/{job['total']} 部"
                except PTSearchUnavailable as err:
                    job["message"] = f"站点暂不可用，已暂停重查：{err}；剩余电影保留在无资源列表"
                    break
                except Exception as err:
                    job["skipped"] += 1
                    job["done"] += 1
                    job["message"] = f"{item.get('title')} 重查失败：{err}"
                    logger.warning(job["message"])
                finally:
                    self.save_data(self._resource_recheck_key, dict(job))
            job["running"] = False
            job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            self.save_data(self._resource_recheck_key, dict(job))
        finally:
            self._resource_recheck_lock.release()

    def _api_clear_download_history(self) -> dict:
        count = len(self._load_stats_history())
        try:
            with self._history_archive_lock:
                with closing(self._history_archive()) as db:
                    with db:
                        db.execute("DELETE FROM history_archive")
        except Exception as err:
            self._report_error("历史归档", f"清理本插件历史归档失败：{err}")
            return {"success": False, "message": "清理历史归档失败，近期记录未清空；请检查插件日志"}
        self.save_data(self._download_history_key, [])
        return {"success": True, "message": f"已清空 {count} 条下载记录"}

    def _api_backfill_download_history(self) -> dict:
        result = self._backfill_download_history(force=True)
        return {
            "success": bool(result.get("success")),
            "message": (
                f"历史补录完成：新增 {result.get('added', 0)} 条，当前共 {result.get('total', 0)} 条"
                if result.get("success") else f"历史补录失败：{result.get('error', '未知错误')}"
            ),
        }

    def _telegram_sources(self) -> List[dict]:
        options = [{"title": "跟随 MoviePilot 默认 Telegram", "value": ""}]
        module = self._telegram_module()
        if not module:
            return options
        try:
            for source, conf in module.get_configs().items():
                name = str(getattr(conf, "name", "") or source)
                options.append({"title": name, "value": str(source)})
        except Exception as err:
            logger.warning(f"读取 Telegram 实例列表失败：{err}")
        return options

    @staticmethod
    def _bytes_to_gb(value: Any) -> float:
        return round(float(value or 0) / (1024 ** 3), 1)

    def _disk_free_bytes(self) -> int:
        return int(shutil.disk_usage(self._disk_guard_path).free)

    def _load_disk_guard_state(self) -> dict:
        value = self.get_data(self._disk_guard_state_key)
        if not isinstance(value, dict):
            value = {}
        return {
            "active": bool(value.get("active")),
            "incident_id": str(value.get("incident_id") or ""),
            "acked": bool(value.get("acked")),
            "activated_at": value.get("activated_at"),
            "last_alert_at": value.get("last_alert_at"),
            "last_checked_at": value.get("last_checked_at"),
            "free_bytes": int(value.get("free_bytes") or 0),
            "recovered": bool(value.get("recovered")),
            "baseline_hashes": list(value.get("baseline_hashes") or []),
            "waiting": list(value.get("waiting") or []),
            "last_error": str(value.get("last_error") or ""),
        }

    def _disk_guard_status(self) -> dict:
        state = self._load_disk_guard_state()
        try:
            free_bytes = self._disk_free_bytes()
            state["free_bytes"] = free_bytes
            state["last_error"] = ""
        except Exception as err:
            state["last_error"] = str(err)
        return {
            **state,
            "enabled": self._disk_guard_enabled,
            "path": self._disk_guard_path,
            "threshold_gb": self._disk_guard_threshold_gb,
            "recover_gb": self._disk_guard_recover_gb,
            "free_gb": self._bytes_to_gb(state.get("free_bytes")),
            "waiting_count": len(state.get("waiting") or []),
        }

    def _scan_disk_usage(self) -> dict:
        """使用 du 统计同一文件系统内的顶层目录，避免把云盘挂载算进本地硬盘。"""
        started = datetime.now()
        try:
            result = subprocess.run(
                ["du", "-x", "-B1", "-d1", self._disk_guard_path],
                capture_output=True,
                text=True,
                timeout=240,
                check=False,
            )
            if result.returncode not in {0, 1}:
                raise RuntimeError((result.stderr or result.stdout or "du 执行失败").strip())
            rows = []
            for line in result.stdout.splitlines():
                size_text, separator, path = line.partition("\t")
                if not separator:
                    continue
                try:
                    size = int(size_text.strip())
                except ValueError:
                    continue
                if path.rstrip("/") == self._disk_guard_path.rstrip("/"):
                    continue
                rows.append({"path": path, "bytes": size, "gb": self._bytes_to_gb(size)})
            rows.sort(key=lambda item: item["bytes"], reverse=True)
            usage = shutil.disk_usage(self._disk_guard_path)
            scan = {
                "success": True,
                "scanned_at": datetime.now().isoformat(timespec="seconds"),
                "duration_seconds": round((datetime.now() - started).total_seconds(), 1),
                "path": self._disk_guard_path,
                "total_gb": self._bytes_to_gb(usage.total),
                "used_gb": self._bytes_to_gb(usage.used),
                "free_gb": self._bytes_to_gb(usage.free),
                "directories": rows,
                "warning": (result.stderr or "").strip()[:1000],
            }
        except Exception as err:
            scan = {
                "success": False,
                "scanned_at": datetime.now().isoformat(timespec="seconds"),
                "path": self._disk_guard_path,
                "error": str(err),
                "directories": [],
            }
        self.save_data(self._disk_scan_key, scan)
        return scan

    def _disk_guard_blocks_new(self) -> bool:
        if not self._disk_guard_enabled:
            return False
        state = self._load_disk_guard_state()
        if state.get("active"):
            return True
        try:
            return self._disk_free_bytes() <= self._disk_guard_threshold_gb * (1024 ** 3)
        except Exception as err:
            # 无法读磁盘时宁可等候，也不能继续把未知状态的磁盘写满。
            self._report_error("硬盘保护", f"硬盘保护无法读取 {self._disk_guard_path}：{err}")
            return True

    @staticmethod
    def _is_guard_target(torrent: Any) -> bool:
        category = str(getattr(torrent, "category", "") or "").upper()
        tags = str(getattr(torrent, "tags", "") or "").upper()
        marker = f"{category},{tags}"
        return "DBONLINE" in marker or "DB_ONLINE" in marker or "MOVIEPILOT" in marker

    def _send_disk_guard_alert(self, state: dict) -> bool:
        free_gb = self._bytes_to_gb(state.get("free_bytes"))
        waiting_count = len(state.get("waiting") or [])
        recovered = bool(state.get("recovered"))
        if recovered:
            headline = "✅ 磁盘空间已恢复，等待后台手动恢复"
            detail = f"剩余 {free_gb}G，已达到恢复线 {self._disk_guard_recover_gb}G。"
        else:
            headline = "⛔ 硬盘空间保护已启动"
            detail = f"剩余 {free_gb}G，低于保护线 {self._disk_guard_threshold_gb}G。"
        text = (
            f"<b>{headline}</b>\n"
            f"{detail}\n"
            f"现有下载继续；新的 JAV / MoviePilot 种子只暂停等候，不删除。\n"
            f"当前保护等候：{waiting_count} 个。\n"
            f"点击“收到”只停止本次每 30 分钟提醒，不会解除保护。"
        )
        try:
            _, result = self._send_telegram_direct(
                title="💽 MoviePilot 硬盘保护",
                text=text,
                userid=self._telegram_target(),
                parse_mode="HTML",
                disable_web_page_preview=True,
                buttons=[[{
                    "text": "收到",
                    "callback_data": (
                        f"[PLUGIN]{self.__class__.__name__}|disk_ack|{state.get('incident_id')}"
                    ),
                }]],
            )
            return bool(result)
        except Exception as err:
            self._report_error("Telegram", f"发送硬盘保护 Telegram 告警失败：{err}", notify=False)
            return False

    def disk_guard_tick(self, force_alert: bool = False) -> None:
        """低空间时暂停所有本插件任务，不影响其他来源的下载。"""
        if not self._enabled or not self._disk_guard_enabled or not self._disk_guard_lock.acquire(blocking=False):
            return
        try:
            now = datetime.now()
            state = self._load_disk_guard_state()
            try:
                free_bytes = self._disk_free_bytes()
                torrents = DownloadChain().list_torrents(include_all_tags=True) or []
            except Exception as err:
                state["last_checked_at"] = now.isoformat(timespec="seconds")
                state["last_error"] = str(err)
                self.save_data(self._disk_guard_state_key, state)
                self._report_error("硬盘保护", f"硬盘保护检查失败：{err}")
                return

            threshold = self._disk_guard_threshold_gb * (1024 ** 3)
            recovery = self._disk_guard_recover_gb * (1024 ** 3)
            owned = {str(row.get("download_id") or "").lower()
                     for row in self._load_download_history() if row.get("download_id")}
            targets = {
                str(getattr(item, "hash", "") or ""): item
                for item in torrents
                if getattr(item, "hash", None) and (
                    str(item.hash).lower() in owned or
                    "智能下载电影" in [t.strip() for t in str(getattr(item, "tags", "") or "").split(",")] or
                    str(getattr(item, "category", "") or "").strip() == self._torrent_category)
            }
            for task_hash, torrent in targets.items():
                if "智能下载电影" not in str(getattr(torrent, "tags", "") or ""):
                    DownloadChain().set_torrents_tag(hashs=[task_hash], tags=["智能下载电影"],
                                                    downloader=getattr(torrent, "downloader", None))

            # 仅针对本插件尚未下载完成的电影任务（不动非本插件任务，也不动已下载完成/已整理做种的种子）。
            def _is_unfinished_plugin_torrent(item: Any) -> bool:
                tags = [t.strip() for t in str(getattr(item, "tags", "") or "").split(",") if t.strip()]
                if "已整理" in tags:
                    return False
                try:
                    prog = float(getattr(item, "progress", 0) or 0)
                except (TypeError, ValueError):
                    prog = 0.0
                return prog < 99.99

            unfinished_targets = {
                task_hash: torrent
                for task_hash, torrent in targets.items()
                if _is_unfinished_plugin_torrent(torrent)
            }

            if free_bytes <= threshold and not state.get("active"):
                state = {
                    "active": True,
                    "incident_id": now.strftime("%Y%m%d%H%M%S"),
                    "acked": False,
                    "activated_at": now.isoformat(timespec="seconds"),
                    "last_alert_at": None,
                    "last_checked_at": now.isoformat(timespec="seconds"),
                    "free_bytes": free_bytes,
                    "recovered": False,
                    "baseline_hashes": [],
                    "waiting": [],
                    "last_error": "",
                }
                logger.warning(
                    f"硬盘保护启动：{self._disk_guard_path} 剩余 {self._bytes_to_gb(free_bytes)}G "
                    f"（<= {self._disk_guard_threshold_gb}G），立即暂停本插件未完成下载 {len(unfinished_targets)} 个并停止新增推送/下载"
                )

            if not state.get("active"):
                state.update({
                    "last_checked_at": now.isoformat(timespec="seconds"),
                    "free_bytes": free_bytes,
                    "last_error": "",
                })
                self.save_data(self._disk_guard_state_key, state)
                return

            # 空间恢复到恢复线以上时，自动解除保护并恢复之前被暂停的本插件未完成种子。
            if free_bytes >= recovery:
                resumed = 0
                failed = []
                for item in state.get("waiting") or []:
                    torrent_hash = str(item.get("hash") or "")
                    torrent = unfinished_targets.get(torrent_hash)
                    if not torrent:
                        continue
                    ok = DownloadChain().start_torrents(
                        hashs=[torrent_hash],
                        downloader=getattr(torrent, "downloader", None) or item.get("downloader"),
                    )
                    if ok:
                        resumed += 1
                    else:
                        failed.append(item)
                if not failed:
                    self.save_data(self._disk_guard_state_key, {
                        "active": False,
                        "incident_id": "",
                        "acked": False,
                        "activated_at": None,
                        "last_alert_at": None,
                        "last_checked_at": now.isoformat(timespec="seconds"),
                        "free_bytes": free_bytes,
                        "recovered": True,
                        "baseline_hashes": [],
                        "waiting": [],
                        "last_error": "",
                    })
                    msg = (
                        f"检测路径：{self._disk_guard_path}\n"
                        f"当前剩余：{self._bytes_to_gb(free_bytes)}G（已达恢复线 {self._disk_guard_recover_gb}G）\n"
                        f"已自动恢复本插件暂停种子 {resumed} 个，推送与下载队列继续运行。"
                    )
                    logger.info(f"硬盘保护自动解除：剩余 {self._bytes_to_gb(free_bytes)}G，已恢复本插件种子 {resumed} 个")
                    self._send_telegram_direct(
                        title="✅ 硬盘空间已恢复，智能电影下载继续",
                        text=msg,
                        userid=self._telegram_target(),
                        disable_web_page_preview=True,
                    )
                    return

            waiting = {
                str(item.get("hash") or ""): item
                for item in state.get("waiting") or []
                if item.get("hash") in unfinished_targets
            }
            for torrent_hash, torrent in unfinished_targets.items():
                if torrent_hash not in waiting:
                    waiting[torrent_hash] = {
                        "hash": torrent_hash,
                        "title": str(getattr(torrent, "title", "") or getattr(torrent, "name", "") or torrent_hash),
                        "category": str(getattr(torrent, "category", "") or ""),
                        "tags": str(getattr(torrent, "tags", "") or ""),
                        "downloader": str(getattr(torrent, "downloader", "") or ""),
                        "added_at": now.isoformat(timespec="seconds"),
                    }
                    logger.warning(f"硬盘保护暂停本插件下载种子：{waiting[torrent_hash]['title']}")
                torrent_state = str(getattr(torrent, "state", "") or "").lower()
                if not torrent_state.startswith(("paused", "stopped")):
                    try:
                        stopped = DownloadChain().stop_torrents(
                            hashs=[torrent_hash],
                            downloader=getattr(torrent, "downloader", None),
                        )
                    except Exception as err:
                        stopped = False
                        self._report_error("硬盘保护", f"硬盘保护暂停种子异常：{waiting[torrent_hash]['title']}：{err}")
                    if not stopped:
                        self._report_error("硬盘保护", f"硬盘保护暂停种子失败：{waiting[torrent_hash]['title']} ({torrent_hash})")

            state.update({
                "waiting": list(waiting.values()),
                "free_bytes": free_bytes,
                "last_checked_at": now.isoformat(timespec="seconds"),
                "recovered": free_bytes >= recovery,
                "last_error": "",
            })
            # 先保存保护状态，Telegram 临时失联也绝不能丢失等待清单。
            self.save_data(self._disk_guard_state_key, state)

            should_alert = force_alert or not state.get("acked")
            last_alert = state.get("last_alert_at")
            if should_alert and last_alert and not force_alert:
                try:
                    should_alert = now - datetime.fromisoformat(str(last_alert)) >= timedelta(minutes=30)
                except (TypeError, ValueError):
                    should_alert = True
            if should_alert and self._send_disk_guard_alert(state):
                state["last_alert_at"] = now.isoformat(timespec="seconds")
            self.save_data(self._disk_guard_state_key, state)
        finally:
            self._disk_guard_lock.release()

    def _ack_disk_guard(self, incident_id: str = "") -> dict:
        state = self._load_disk_guard_state()
        if not state.get("active"):
            return {"success": True, "message": "当前没有硬盘保护告警"}
        if incident_id and incident_id != state.get("incident_id"):
            return {"success": False, "message": "这条告警已经过期"}
        state["acked"] = True
        self.save_data(self._disk_guard_state_key, state)
        return {"success": True, "message": "已收到，本次低空间告警不再重复提醒"}

    def _resume_disk_guard_waiting(self) -> dict:
        """空间清理后由用户在插件后台手动恢复，绝不删除种子。"""
        if not self._disk_guard_lock.acquire(blocking=False):
            return {"success": False, "message": "硬盘保护正在检查，请稍后重试"}
        try:
            state = self._load_disk_guard_state()
            if not state.get("active"):
                return {"success": True, "message": "硬盘保护未启动，无需恢复"}
            try:
                free_bytes = self._disk_free_bytes()
            except Exception as err:
                return {"success": False, "message": f"读取磁盘空间失败：{err}"}
            if free_bytes < self._disk_guard_recover_gb * (1024 ** 3):
                return {
                    "success": False,
                    "message": (
                        f"当前仅剩 {self._bytes_to_gb(free_bytes)}G，需达到 "
                        f"{self._disk_guard_recover_gb}G 才能恢复"
                    ),
                }

            torrents = DownloadChain().list_torrents(include_all_tags=True) or []
            current = {
                str(getattr(item, "hash", "") or ""): item
                for item in torrents if getattr(item, "hash", None)
            }
            failed = []
            resumed = 0
            for item in state.get("waiting") or []:
                torrent_hash = str(item.get("hash") or "")
                torrent = current.get(torrent_hash)
                if not torrent:
                    continue
                ok = DownloadChain().start_torrents(
                    hashs=[torrent_hash],
                    downloader=getattr(torrent, "downloader", None) or item.get("downloader"),
                )
                if ok:
                    resumed += 1
                else:
                    failed.append(item)
            if failed:
                state["waiting"] = failed
                state["free_bytes"] = free_bytes
                state["last_error"] = f"有 {len(failed)} 个种子恢复失败"
                self.save_data(self._disk_guard_state_key, state)
                return {
                    "success": False,
                    "message": f"已恢复 {resumed} 个，仍有 {len(failed)} 个失败并继续保留等候",
                }

            self.save_data(self._disk_guard_state_key, {
                "active": False,
                "incident_id": "",
                "acked": False,
                "activated_at": None,
                "last_alert_at": None,
                "last_checked_at": datetime.now().isoformat(timespec="seconds"),
                "free_bytes": free_bytes,
                "recovered": True,
                "baseline_hashes": [],
                "waiting": [],
                "last_error": "",
            })
            logger.info(f"硬盘保护已手动解除：恢复 qB 等候种子 {resumed} 个，MP 队列将继续自动提交")
            return {"success": True, "message": f"保护已解除，恢复 {resumed} 个种子；MP 等候队列将继续"}
        finally:
            self._disk_guard_lock.release()

    @staticmethod
    def _site_options() -> List[dict]:
        """读取 MoviePilot 已配置站点，供插件页面多选。"""
        try:
            options = []
            for site in SiteOper().list_order_by_pri() or []:
                site_id = getattr(site, "id", None)
                if not site_id:
                    continue
                name = str(getattr(site, "name", "") or getattr(site, "domain", "") or f"站点 {site_id}")
                domain = str(getattr(site, "domain", "") or "")
                options.append({
                    "title": f"{name} · {domain}" if domain and domain not in name else name,
                    "value": int(site_id),
                })
            return options
        except Exception as err:
            logger.warning(f"读取 MoviePilot 站点列表失败：{err}")
            return []

    @staticmethod
    def _site_record_indexer(site: Any) -> Optional[dict]:
        """把 MoviePilot 站点数据库记录转换成搜索器配置。

        定时任务没有 Web 用户上下文，不能依赖 ``SitesHelper.get_indexers``；
        M-Team 的 API 配置本来就保存在站点表中，可安全地直接构造索引器。
        """
        site_id = getattr(site, "id", None)
        if not site_id or getattr(site, "is_active", True) is False:
            return None
        domain = str(getattr(site, "domain", "") or "").strip()
        url = str(getattr(site, "url", "") or "").strip()
        if "m-team" not in f"{domain} {url}".lower():
            return None
        return {
            "id": int(site_id),
            "name": str(getattr(site, "name", "") or domain or f"站点 {site_id}"),
            "domain": url or domain,
            "url": url,
            "cookie": getattr(site, "cookie", None),
            "ua": getattr(site, "ua", None),
            "proxy": getattr(site, "proxy", None),
            "pri": getattr(site, "pri", None),
            "downloader": getattr(site, "downloader", None),
            "apikey": getattr(site, "apikey", None),
            "token": getattr(site, "token", None),
            "timeout": getattr(site, "timeout", None) or 15,
            "parser": "mTorrent",
        }

    def _site_indexers_for_search(self) -> Tuple[Dict[int, dict], List[int]]:
        """返回后台可用站点；所选站点失效时回退到当前启用的 M-Team。"""
        records = list(SiteOper().list_order_by_pri() or [])
        by_id = {int(getattr(site, "id")): site for site in records if getattr(site, "id", None)}
        selected = list(dict.fromkeys(int(value) for value in self._site_ids))
        indexers: Dict[int, dict] = {}
        unresolved = []
        for site_id in selected:
            direct = self._site_record_indexer(by_id.get(site_id)) if site_id in by_id else None
            if direct:
                indexers[site_id] = direct
            else:
                unresolved.append(site_id)

        # 其他类型站点仍交给 MoviePilot 原生辅助器；只有确实需要时才调用，
        # 避免无用户上下文的定时任务被“用户未认证”拦截。
        if unresolved:
            try:
                helper_indexers = {int(site.get("id")): site
                                   for site in (SitesHelper().get_indexers() or []) if site.get("id")}
                for site_id in unresolved:
                    if site_id in helper_indexers:
                        indexers[site_id] = helper_indexers[site_id]
            except Exception as err:
                logger.warning(f"读取 MoviePilot 原生站点索引失败：{type(err).__name__}")

        effective = [site_id for site_id in selected if site_id in indexers]
        if effective:
            return indexers, effective

        # 保存过的站点 ID 被删除/停用时，不让整轮补位永久卡死。
        for site in records:
            direct = self._site_record_indexer(site)
            if direct:
                indexers[direct["id"]] = direct
        effective = list(indexers)
        if effective:
            logger.warning(f"所选站点 {selected} 当前不可用，本轮自动回退到启用站点 {effective}")
        return indexers, effective

    def _ui_status_data(self) -> dict:
        suppressed = self._load_suppressed()
        cache = self.get_data(self._scan_cache_key)
        queue = self._load_download_queue()
        no_resource, _ = self._enrich_no_resource_items(self._load_no_resource(), fetch_tmdb=False)
        history = self._load_download_history()
        active_count, active_items = self._active_download_snapshot()
        active_breakdown = self._active_download_breakdown()
        annual_occupied = active_breakdown["annual"]
        non_annual_occupied = active_breakdown["random"]
        stats_history = [item for item in self._load_stats_history() if self._is_history_completed(item)]
        annual_history_count = sum(item.get("source") == "annual" for item in stats_history)
        return {
            "summary": {
                "plugin_version": self.plugin_version,
                "tmdb_image_domain": str(getattr(settings, "TMDB_IMAGE_DOMAIN", "image.tmdb.org") or "image.tmdb.org").strip(),
                "enabled": self._enabled,
                "auto_push": self._auto_push,
                "auto_download": self._auto_download,
                "random_download_enabled": self._random_download_enabled,
                "annual_dispatch_enabled": self._annual_dispatch_enabled,
                "annual_last_check_at": self.get_data(self._annual_last_check_key) or "",
                "site_cooldown_until": self.get_data(self._pt_cooldown_key) or 0,
                "annual_dispatch_count": self._annual_dispatch_count,
                "annual_max_active_downloads": self._annual_max_active_downloads,
                "cron": self._cron,
                "push_interval_minutes": self._push_interval_minutes,
                "cache_count": len(cache) if isinstance(cache, dict) else 0,
                "queue_count": len(queue),
                "no_resource_count": len(no_resource),
                "non_annual_queue_count": sum(item.get("source") != "annual" for item in queue),
                "history_count": self._history_total_count(history),
                "non_annual_history_count": len(stats_history) - annual_history_count,
                "suppressed_count": len(suppressed),
                "active_downloads": active_count,
                "occupied_download_slots": annual_occupied + non_annual_occupied,
                "annual_occupied_download_slots": annual_occupied,
                "non_annual_occupied_download_slots": non_annual_occupied,
                "other_active_downloads": active_breakdown["external"],
                "total_active_downloads": active_breakdown["total"],
                "non_annual_active_downloads": sum(item.get("source") != "annual" for item in active_items),
                "active_download_items": active_items,
                "annual_history_count": annual_history_count,
                "max_active_downloads": self._max_active_downloads,
                "limit": self._limit,
                "test_limit": self._test_limit,
                "site_ids": self._site_ids,
                "excluded_countries": self._excluded_countries,
                "yiyi_library": self._get_yiyi_library_summary(),
                "queue_pause_threshold": self._queue_pause_threshold,
                "country_options": ["印度", "伊朗", "泰国", "土耳其", "俄罗斯", "巴西", "墨西哥", "西班牙", "意大利", "法国", "德国", "日本", "韩国", "英国", "美国", "中国大陆", "中国香港", "中国台湾"],
                "site_options": self._site_options(),
                "min_score": self._min_score,
                "min_votes": self._min_votes,
                "bucket_rules": self._normalize_bucket_rules(self._bucket_rules),
                "catalog_mode": "douban",
                "max_searches": self._max_searches,
                "pt_daily_limit": self._pt_total_daily_limit,
                "pt_used_24h": self._pt_quota_status()["used"],
                "pt_recover_at": self._pt_quota_status()["recover_at"],
                "min_seeders": self._min_seeders,
            },
            "queue": list(queue),
            "active_search": dict(self._active_search_probe) if self._active_search_probe else None,
            "no_resource": list(reversed(no_resource)),
            "resource_recheck": self.get_data(self._resource_recheck_key) or {},
            "subscribe_job": dict(self._subscribe_job_state),
            "history": list(reversed(history)),
            "logs": list(reversed(self._load_plugin_logs())),
            "run_status": self._display_run_status(self.get_data(self._run_status_key) or {}),
            "suppressed": [
                {"tmdb_id": tmdb_id, **item}
                for tmdb_id, item in sorted(
                    suppressed.items(),
                    key=lambda row: str(row[1].get("added_at", "")),
                    reverse=True,
                )
            ],
            "telegram": {
                "enabled": self._telegram_enabled,
                "source": self._telegram_source,
                "admins_override": self._telegram_admins_override,
                "chat_id_override": self._telegram_chat_id_override,
                "effective_admins": ", ".join(sorted(self._telegram_admins())),
                "effective_chat_id": self._telegram_target() or "",
                "sources": self._telegram_sources(),
            },
            "disk_guard": self._disk_guard_status(),
            "disk_scan": self.get_data(self._disk_scan_key) or {},
            "monthly_tasks": self._monthly_task_summaries(),
            "monthly_archives": self._monthly_archive_summaries(),
            "catalog_push_history": self._load_catalog_push_history(),
        }

    @staticmethod
    def _password_digest(password: str, salt_hex: str) -> str:
        return hashlib.pbkdf2_hmac(
            "sha256",
            str(password).encode("utf-8"),
            bytes.fromhex(salt_hex),
            260_000,
        ).hex()

    def _ensure_access_password(self) -> None:
        """确保访问密码已初始化。

        安全修复：早期版本把固定盐和 PBKDF2 摘要硬编码在源码里。旧仓库是私有的，
        但一旦源码公开，任何拿到文件的人都可以离线穷举出那个固定密码。
        现在优先读取环境变量（SMARTMOVIEPUSH_ACCESS_SALT / _DIGEST），
        源码中不再包含可用作破解起点的真实哈希。
        """
        salt = os.environ.get("SMARTMOVIEPUSH_ACCESS_SALT", "").strip()
        digest = os.environ.get("SMARTMOVIEPUSH_ACCESS_DIGEST", "").strip()
        if salt and digest:
            auth = self.get_data(self._access_auth_key)
            if (isinstance(auth, dict)
                    and secrets.compare_digest(str(auth.get("salt") or ""), salt)
                    and secrets.compare_digest(str(auth.get("digest") or ""), digest)):
                return
            self.save_data(self._access_auth_key, {
                "salt": salt, "digest": digest,
                "created_at": datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
                "mode": "env",
            })
            self.save_data(self._access_sessions_key, [])
            logger.info("智能下载电影资源_惹咪之北已按环境变量初始化访问密码")
            return
        # 未配置环境变量时保留既有数据；全新安装则给出明确提示而不是注入旧哈希。
        if isinstance(self.get_data(self._access_auth_key), dict):
            return
        logger.warning(
            "智能下载电影资源_惹咪之北未配置访问密码：设置环境变量 "
            "SMARTMOVIEPUSH_ACCESS_SALT 与 SMARTMOVIEPUSH_ACCESS_DIGEST 后重启 MoviePilot"
        )

    def _access_password_configured(self) -> bool:
        auth = self.get_data(self._access_auth_key)
        return bool(isinstance(auth, dict) and auth.get("salt") and auth.get("digest"))

    def _valid_access_token(self, token: Any) -> bool:
        # 未配置环境变量访问密码的新安装默认直接放行，不再锁死在密码界面。
        if not self._access_password_configured():
            return True
        raw_token = str(token or "").strip()
        if not raw_token:
            return False
        now = datetime.now(tz=pytz.timezone(settings.TZ))
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        valid = False
        retained = []
        for session in self.get_data(self._access_sessions_key) or []:
            if not isinstance(session, dict):
                continue
            expires_at = self._parse_history_time(session.get("expires_at"), pytz.timezone(settings.TZ))
            if not expires_at or expires_at <= now:
                continue
            retained.append(session)
            if secrets.compare_digest(str(session.get("token_hash") or ""), token_hash):
                valid = True
        self.save_data(self._access_sessions_key, retained[-20:])
        return valid

    def _api_auth_check(self, payload: dict = Body(default={})) -> dict:
        valid = self._valid_access_token((payload or {}).get("access_token"))
        return {
            "success": valid,
            "unlocked": valid,
            "message": "已解锁" if valid else "首次使用请联系 @SDFSDFSF12321 获取密码",
        }

    def _api_auth_unlock(self, payload: dict = Body(default={})) -> dict:
        password = str((payload or {}).get("password") or "")
        auth = self.get_data(self._access_auth_key) or {}
        salt = str(auth.get("salt") or "")
        expected = str(auth.get("digest") or "")
        if not salt or not expected:
            token = secrets.token_urlsafe(32)
            return {
                "success": True,
                "unlocked": True,
                "access_token": token,
                "expires_at": (datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(days=365)).isoformat(timespec="seconds"),
                "message": "未配置访问密码保护，已直接解锁",
            }
        actual = self._password_digest(password, salt)
        if not secrets.compare_digest(actual, expected):
            self._append_plugin_log("访问验证", "插件访问密码输入错误", "warning")
            return {"success": False, "message": "密码错误，请联系 @SDFSDFSF12321 获取密码"}
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(days=365)
        sessions = self.get_data(self._access_sessions_key) or []
        sessions.append({
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "created_at": datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
            "expires_at": expires_at.isoformat(timespec="seconds"),
        })
        self.save_data(self._access_sessions_key, sessions[-20:])
        self._append_plugin_log("访问验证", "当前浏览器已成功解锁插件")
        return {
            "success": True,
            "unlocked": True,
            "access_token": token,
            "expires_at": expires_at.isoformat(timespec="seconds"),
            "message": "插件已解锁",
        }

    def _api_auth_lock(self, payload: dict = Body(default={})) -> dict:
        raw_token = str((payload or {}).get("access_token") or "")
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest() if raw_token else ""
        sessions = [
            session for session in (self.get_data(self._access_sessions_key) or [])
            if not secrets.compare_digest(str(session.get("token_hash") or ""), token_hash)
        ]
        self.save_data(self._access_sessions_key, sessions)
        return {"success": True, "message": "插件已锁定"}

    def _api_secure_status(self, payload: dict = Body(default={})) -> dict:
        if not self._valid_access_token((payload or {}).get("access_token")):
            return {"success": False, "locked": True, "message": "插件未解锁"}
        return {"success": True, "data": self._ui_status_data()}

    @staticmethod
    def _is_history_completed(item: Any) -> bool:
        """仅将已下载完成、MP 已整理（移动改名）或 Emby 已入库的条目计入「下载记录」，与「正在下载」互斥。"""
        if not isinstance(item, dict):
            return False
        if (
            item.get("download_completed_at")
            or item.get("organized_at")
            or item.get("in_emby")
            or item.get("emby_verified_at")
        ):
            return True
        return str(item.get("status") or "").strip().lower() in {
            "completed", "downloaded", "organized", "ingested", "in_emby",
        }

    def _api_secure_history(self, payload: dict = Body(default={})) -> dict:
        payload = payload or {}
        if not self._valid_access_token(payload.get("access_token")):
            return {"success": False, "locked": True, "message": "插件未解锁"}
        try:
            page = max(1, int(payload.get("page") or 1))
            page_size = int(payload.get("page_size") or 100)
        except (TypeError, ValueError):
            return {"success": False, "message": "页码或每页数量不正确"}
        if page_size not in {20, 50, 100}:
            return {"success": False, "message": "每页只能选择 20、50 或 100 条"}
        timezone = pytz.timezone(settings.TZ)
        now = datetime.now(tz=timezone)
        source = str(payload.get("source") or "all")
        if source not in {"all", "annual", "non_annual"}:
            return {"success": False, "message": "未知的下载记录来源"}
        history = [item for item in self._load_stats_history()
                   if self._is_history_completed(item)
                   and (source == "all" or (item.get("source") == "annual") == (source == "annual"))]
        dated = []
        for item in history:
            submitted_at = self._parse_history_time(item.get("submitted_at"), timezone)
            if submitted_at:
                dated.append((submitted_at, item))
        dates = sorted({submitted_at.date().isoformat() for submitted_at, _ in dated}, reverse=True)
        period = str(payload.get("period") or "all").strip()
        if period not in {"all", "date", "today", "yesterday", "week", "month", "last_month", "year"}:
            return {"success": False, "message": "未知的时间范围"}
        selected_date = str(payload.get("date") or "").strip()
        if period == "date" and selected_date not in dates:
            return {"success": False, "message": "所选日期没有本插件提交的记录"}
        time_range = self._stats_range(period, now) if period not in {"all", "date"} else None
        status = str(payload.get("status") or "all").strip()
        statuses = {"all", "emby_ingested", "awaiting_library", "unfinished",
                    "organized", "organized_not_ingested", "organize_failed"}
        if status not in statuses:
            return {"success": False, "message": "未知的下载状态"}
        search = str(payload.get("search") or "").strip().casefold()[:100]
        matching = [item for submitted_at, item in dated
                    if (period != "date" or submitted_at.date().isoformat() == selected_date)
                    and (not time_range or time_range[0] <= submitted_at < time_range[1])
                    and (not search or search in str(item.get("title") or "").casefold()
                         or search in str(item.get("media_title") or "").casefold()
                         or search in str(item.get("tmdb_id") or "").casefold())]
        matching = [{**item, "view_status": self._history_view_status(item, now, timezone)}
                    for item in matching]
        status_counts = {key: 0 for key in statuses}
        status_counts["all"] = len(matching)
        for item in matching:
            status_counts[item["view_status"]] += 1
        if status != "all":
            matching = [item for item in matching if item["view_status"] == status]
        matching.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        total = len(matching)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        start = (page - 1) * page_size
        return {"success": True, "data": {
            "dates": dates, "date": selected_date, "period": period, "source": source,
            "status": status, "status_counts": status_counts,
            "items": matching[start:start + page_size],
            "total": total, "page": page, "page_size": page_size,
        }}

    def _api_secure_monthly(self, payload: dict = Body(default={})) -> dict:
        payload = payload or {}
        if not self._valid_access_token(payload.get("access_token")):
            return {"success": False, "locked": True, "message": "插件未解锁"}
        archive_key = str(payload.get("archive_key") or "")
        if payload.get("archive_year") and payload.get("archive_month") is not None:
            try:
                task = self._load_monthly_archive_month(int(payload["archive_year"]),
                                                        int(payload["archive_month"]))
            except (TypeError, ValueError):
                return {"success": False, "message": "年份或月份无效"}
        else:
            task = (self._load_monthly_archive(archive_key) if archive_key else
                    self._monthly_task(str(payload.get("task_id") or "")))
        if not task:
            return {"success": False, "message": "已扫描月份不存在"}
        try:
            page = max(1, int(payload.get("page") or 1))
            page_size = min(1000, max(10, int(payload.get("page_size") or 30)))
            minimum = float(payload.get("min_score") if payload.get("min_score") is not None
                            else task.get("min_score") or 0)
            selected_month = int(payload.get("release_month") or 0)
        except (TypeError, ValueError):
            return {"success": False, "message": "页码、每页条数或评分无效"}
        if not 0 <= minimum <= 10 or not 0 <= selected_month <= 12:
            return {"success": False, "message": "评分应为 0–10 分"}
        history = {}
        for item in self._load_stats_history():
            movie_id = str(item.get("tmdb_id") or "")
            if movie_id and (movie_id not in history or str(item.get("submitted_at") or "") > str(history[movie_id].get("submitted_at") or "")):
                history[movie_id] = item
        try:
            active_rows = DownloadChain().downloading() or []
            active_ids = self._mp_active_movie_ids(active_rows)
            active_hashes = {str(self._download_value(
                row, "download_hash", "hash", "torrent_hash", "infohash", "info_hash") or "").strip().lower()
                for row in active_rows}
            active_hashes.discard("")
        except Exception as err:
            logger.warning(f"年度名单暂不能核对正在下载任务：{type(err).__name__}")
            active_ids, active_hashes = set(), set()
        active_sources = {}
        for movie_id, record in history.items():
            if record.get("download_id") and str(record["download_id"]).strip().lower() in active_hashes:
                active_ids.add(movie_id)
                active_sources[movie_id] = str(record.get("source") or "legacy")
        queue_by_id = {str(item.get("tmdb_id")): item for item in self._load_download_queue()}
        queue_ids = set(queue_by_id)
        no_resource_ids = {str(item.get("tmdb_id")) for item in self._load_no_resource()}
        pushed_ids = set(self._load_recent_pushes())
        suppressed_ids = set(self._load_suppressed())
        cache = self._load_scan_cache(include_expired=True)
        library_snapshot = self._library_snapshot_for_scan(force=bool(payload.get("refresh_library")))
        now = datetime.now(tz=pytz.timezone(settings.TZ))
        selected_date = str(payload.get("date") or "").strip()
        selected_category = str(payload.get("category") or "all")
        if selected_category not in {"all", "mainstream", "high_quality"}:
            return {"success": False, "message": "电影分类无效"}
        rows = []
        counts = {}
        for item in task.get("candidates") or []:
            categories = item.get("categories") or []
            if float(item.get("score") or 0) < minimum and not (task["month"] == 0 and "mainstream" in categories):
                continue
            if selected_category != "all" and selected_category not in categories:
                continue
            if selected_month and str(item.get("release_date") or "")[5:7] != f"{selected_month:02d}":
                continue
            if selected_date and str(item.get("release_date") or "") != selected_date:
                continue
            movie_id = str(item.get("tmdb_id"))
            # 名单只来自 TMDB；打开名单不预查 PT，避免数百部影片耗尽站点额度。
            record = history.get(movie_id)
            in_emby = bool(library_snapshot and movie_id in library_snapshot["tmdb_ids"])
            if record:
                status = self._history_view_status(record, now, pytz.timezone(settings.TZ))
                if in_emby:
                    # 外部方式先入库时，只更新候选名单状态；不伪造本插件下载完成记录。
                    status = "emby_ingested" if record.get("download_completed_at") else "library"
                elif library_snapshot and status == "emby_ingested":
                    stale = {key: value for key, value in record.items()
                             if key not in {"emby_ingested_at", "emby_server", "emby_item_id"}}
                    stale["status"] = "organized" if stale.get("organized_at") else "download_completed"
                    status = self._history_view_status(stale, now, pytz.timezone(settings.TZ))
            elif in_emby:
                status = "library"
            elif movie_id in queue_ids:
                status = "queued"
            elif movie_id in no_resource_ids:
                status = "no_resource"
            elif movie_id in pushed_ids:
                status = "pushed"
            elif movie_id in suppressed_ids:
                status = "suppressed"
            else:
                status = "library" if (cache.get(movie_id) or {}).get("status") == "library" else "candidate"
            if not in_emby and movie_id in active_ids:
                status = "downloading"
            counts[status] = counts.get(status, 0) + 1
            rows.append({key: value for key, value in item.items() if key != "info"} |
                        {"status": status,
                         "download_source": active_sources.get(movie_id, "external") if status == "downloading" else "",
                         "queue_source": (queue_by_id.get(movie_id) or {}).get("source") or "random"
                         if status == "queued" else ""})
        rows.sort(key=lambda item: (-int(item.get("vote_count") or 0),
                                    -float(item.get("score") or 0), str(item.get("tmdb_id"))))
        counts["all"] = len(rows)
        counts["not_downloaded"] = sum(row["status"] in {"candidate", "pushed", "queued"} for row in rows)
        counts["emby_all"] = counts.get("emby_ingested", 0) + counts.get("library", 0)
        search = str(payload.get("search") or "").strip().casefold()[:100]
        if search:
            rows = [item for item in rows if search in str(item.get("display_title") or item.get("title") or "").casefold()
                    or search in str(item.get("title") or "").casefold()
                    or search in str(item.get("tmdb_id") or "")]
        status_filter = str(payload.get("status") or "all")
        if status_filter == "not_downloaded":
            rows = [item for item in rows if item["status"] in {"candidate", "pushed", "queued"}]
        elif status_filter == "emby_all":
            rows = [item for item in rows if item["status"] in {"emby_ingested", "library"}]
        elif status_filter != "all":
            rows = [item for item in rows if item["status"] == status_filter]
        total = len(rows)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        return {"success": True, "data": {
            "task": {key: value for key, value in task.items() if key != "candidates"} | {
                "candidate_count": counts["all"]},
            "items": rows[(page - 1) * page_size:page * page_size], "counts": counts,
            "total": total, "page": page, "page_size": page_size, "date": selected_date,
            "emby_fresh": bool(library_snapshot),
            "batch_progress": dict(self._monthly_batch_job)
                if self._monthly_batch_job.get("year") == task["year"]
                and self._monthly_batch_job.get("month") == task["month"] else {},
        }}

    def _api_monthly_action(self, action: str, payload: dict) -> dict:
        task_id = str(payload.get("task_id") or "")
        task = self._monthly_task(task_id) if task_id else None
        if action == "monthly_save":
            try:
                year = int(payload.get("year"))
                month = int(payload.get("month"))
                minimum = float(payload.get("min_score"))
                min_votes = int(payload.get("min_votes") if payload.get("min_votes") is not None else 50)
            except (TypeError, ValueError):
                return {"success": False, "message": "年份、月份和最低评分必须是数字"}
            now = datetime.now(tz=pytz.timezone(settings.TZ))
            if not (1900 <= year <= now.year and 0 <= month <= 12 and 0 <= minimum <= 10
                    and 0 <= min_votes <= 10000):
                return {"success": False, "message": "请选择有效年份、0–10 分和 0–10000 人评价"}
            if month and (year, month) > (now.year, now.month):
                return {"success": False, "message": "不能扫描未来月份"}
            with self._monthly_tasks_lock:
                tasks = self._load_monthly_tasks()
                if not task and len(tasks) >= 5:
                    return {"success": False, "message": "最多只能设置 5 个独立任务"}
                if task and task.get("scan_state") == "running":
                    return {"success": False, "message": "该月份正在扫描，完成后再修改"}
                task_id = task_id if task else secrets.token_hex(6)
                updated = {
                    "id": task_id, "year": year, "month": month, "min_score": minimum,
                    "min_votes": min_votes,
                    "active": False, "scan_state": "pending", "scan_error": "",
                    "scan_progress": "等待扫描", "candidates": [], "scanned_at": "",
                    "created_at": (task or {}).get("created_at") or now.isoformat(timespec="seconds"),
                }
                tasks = [item for item in tasks if item.get("id") != task_id] + [updated]
                self.save_data(self._monthly_tasks_key, tasks)
            threading.Thread(target=self._scan_monthly_task, args=(task_id,), daemon=True).start()
            return {"success": True, "message": f"{year} 年{'全年' if month == 0 else str(month) + ' 月'}任务已保存，正在扫描完整候选名单"}
        if not task:
            return {"success": False, "message": "月份任务不存在"}
        if action == "monthly_rescan":
            if task.get("scan_state") == "running":
                return {"success": False, "message": "扫描已经在运行"}
            self._update_monthly_task(task_id, scan_state="running", scan_error="", scan_progress="准备重新扫描")
            threading.Thread(target=self._scan_monthly_task, args=(task_id,), daemon=True).start()
            return {"success": True, "message": "已开始重新扫描；旧名单会在新名单完整获取后替换"}
        if action in {"monthly_start", "monthly_pause"}:
            return {"success": False, "message": "旧年度自动任务已停用；请先勾选影片加入年度候选，再到首页控制推送"}
        if action == "monthly_delete":
            with self._monthly_tasks_lock:
                self.save_data(self._monthly_tasks_key,
                               [item for item in self._load_monthly_tasks() if item.get("id") != task_id])
            return {"success": True, "message": "月份任务及候选名单已删除；已有下载记录和已提交任务不受影响"}
        return {"success": False, "message": "未知的月份任务操作"}

    def _history_view_status(self, item: dict, now: datetime, timezone) -> str:
        """整理后留出 24 小时上传/扫描窗口，超时未入库单独列为待排查。"""
        if item.get("emby_ingested_at"):
            return "emby_ingested"
        if item.get("organized_at"):
            organized_at = self._parse_history_time(item.get("organized_at"), timezone)
            if organized_at and now - organized_at >= timedelta(hours=24):
                return "organized_not_ingested"
            return "organized"
        if item.get("organize_failed_at"):
            return "organize_failed"
        if item.get("download_completed_at"):
            return "awaiting_library"
        return "unfinished"

    def _api_ui_config(self, payload: dict = Body(default={})) -> dict:
        payload = dict(payload or {})
        if not self._valid_access_token(payload.pop("access_token", "")):
            return {"success": False, "locked": True, "message": "插件未解锁"}
        numeric_rules = {
            "limit": (1, 200, "每轮数量"),
            "test_limit": (1, 50, "立即运行数量"),
            "max_active_downloads": (1, 100, "随机电影同时下载上限"),
            "max_searches": (1, 200, "每轮搜索候选数"),
            "pt_daily_limit": (0, 5000, "24小时站点搜索上限"),
            "min_seeders": (0, 10000, "种子最低做种人数"),
            "min_votes": (0, 100000, "TMDB 最低评价人数"),
            "annual_dispatch_count": (1, 50, "年度每分钟最多新增数量"),
            "annual_max_active_downloads": (1, 50, "年度同时下载上限"),
            "disk_guard_threshold_gb": (1, None, "停止新增阈值"),
            "disk_guard_recover_gb": (1, None, "允许恢复阈值"),
        }
        parsed_numbers = {}
        for key, (minimum, maximum, label) in numeric_rules.items():
            if key not in payload:
                continue
            try:
                raw = payload[key]
                value = int(raw)
                if isinstance(raw, bool) or str(raw).strip() != str(value):
                    raise ValueError()
            except (TypeError, ValueError):
                return {"success": False, "message": f"{label}必须是整数"}
            if value < minimum or (maximum is not None and value > maximum):
                scope = f"{minimum}–{maximum}" if maximum is not None else f"至少 {minimum}"
                return {"success": False, "message": f"{label}须在 {scope} 范围内"}
            parsed_numbers[key] = value
        if "min_score" in payload:
            try:
                score = float(payload["min_score"])
            except (TypeError, ValueError):
                return {"success": False, "message": "TMDB 最低评分必须是数字"}
            if not 0 <= score <= 10:
                return {"success": False, "message": "TMDB 最低评分须在 0–10 范围内"}
        if "site_ids" in payload:
            if not isinstance(payload["site_ids"], list):
                return {"success": False, "message": "资源搜索站点格式错误"}
            selected = []
            for raw in payload["site_ids"]:
                try:
                    site_id = int(raw)
                except (TypeError, ValueError):
                    return {"success": False, "message": "资源搜索站点包含无效 ID"}
                if site_id > 0 and site_id not in selected:
                    selected.append(site_id)
            if not selected:
                return {"success": False, "message": "请至少选择一个资源搜索站点"}
        threshold = parsed_numbers.get("disk_guard_threshold_gb", self._disk_guard_threshold_gb)
        recover = parsed_numbers.get("disk_guard_recover_gb", self._disk_guard_recover_gb)
        if recover <= threshold:
            return {"success": False, "message": "允许恢复阈值须大于停止新增阈值"}
        if "enabled" in payload:
            self._enabled = bool(payload.get("enabled"))
        if "auto_push" in payload:
            self._auto_push = bool(payload.get("auto_push"))
            if not self._auto_push:
                self.save_data(self._pt_limit_paused_key, None)
        if "auto_download" in payload:
            self._auto_download = bool(payload.get("auto_download"))
        if "random_download_enabled" in payload:
            self._random_download_enabled = bool(payload.get("random_download_enabled"))
        if "push_interval_minutes" in payload:
            self._push_interval_minutes = self._normalize_push_interval(
                payload.get("push_interval_minutes")
            )
            self._cron = self._cron_for_interval(self._push_interval_minutes)
        if "telegram_enabled" in payload:
            self._telegram_enabled = bool(payload.get("telegram_enabled"))
        if "source" in payload:
            self._telegram_source = str(payload.get("source") or "").strip()
        if "admins_override" in payload:
            self._telegram_admins_override = str(payload.get("admins_override") or "").strip()
        if "chat_id_override" in payload:
            self._telegram_chat_id_override = str(payload.get("chat_id_override") or "").strip()
        if any(key in payload for key in ("telegram_enabled", "source", "admins_override", "chat_id_override")):
            self._configure_custom_telegram_bot()
        if "disk_guard_enabled" in payload:
            self._disk_guard_enabled = bool(payload.get("disk_guard_enabled"))
        if "disk_guard_path" in payload:
            self._disk_guard_path = str(payload.get("disk_guard_path") or "/home").strip()
        if "disk_guard_threshold_gb" in payload:
            self._disk_guard_threshold_gb = max(1, int(payload.get("disk_guard_threshold_gb") or 300))
        if "disk_guard_recover_gb" in payload:
            self._disk_guard_recover_gb = max(
                self._disk_guard_threshold_gb + 1,
                int(payload.get("disk_guard_recover_gb") or 350),
            )
        if "limit" in payload:
            self._limit = parsed_numbers["limit"]
        if "test_limit" in payload:
            self._test_limit = parsed_numbers["test_limit"]
        if "queue_pause_threshold" in payload:
            try:
                self._queue_pause_threshold = max(0, min(int(payload.get("queue_pause_threshold") or 0), 5000))
            except (TypeError, ValueError):
                self._queue_pause_threshold = 100
        if "excluded_countries" in payload:
            raw_ec = payload.get("excluded_countries")
            if isinstance(raw_ec, list):
                self._excluded_countries = list(dict.fromkeys(str(v).strip() for v in raw_ec if str(v).strip()))
            elif isinstance(raw_ec, str):
                self._excluded_countries = list(dict.fromkeys(v.strip() for v in raw_ec.replace("，", ",").replace(";", ",").split(",") if v.strip()))
            else:
                self._excluded_countries = []
        if "site_ids" in payload:
            selected = []
            for value in payload.get("site_ids") or []:
                try:
                    site_id = int(value)
                    if site_id > 0 and site_id not in selected:
                        selected.append(site_id)
                except (TypeError, ValueError):
                    continue
            if selected:
                self._site_ids = selected
                self._site_id = selected[0]
        if "min_score" in payload:
            self._min_score = max(0.0, min(float(payload.get("min_score") or 0), 10.0))
        if "max_active_downloads" in payload:
            self._max_active_downloads = parsed_numbers["max_active_downloads"]
        if "max_searches" in payload:
            self._max_searches = parsed_numbers["max_searches"]
            if "limit" not in payload:
                self._limit = self._max_searches
        if "pt_daily_limit" in payload:
            self._pt_total_daily_limit = parsed_numbers["pt_daily_limit"]
        if "min_seeders" in payload:
            self._min_seeders = parsed_numbers["min_seeders"]
        if "min_votes" in payload:
            self._min_votes = parsed_numbers["min_votes"]
        if "bucket_rules" in payload and isinstance(payload.get("bucket_rules"), list):
            normalized = self._normalize_bucket_rules(payload.get("bucket_rules"))
            enabled_sum = sum(int(b.get("count") or 0) for b in normalized if b.get("enabled", True))
            if enabled_sum > self._max_searches:
                return {
                    "success": False,
                    "message": f"各分组分配合计 {enabled_sum} 部，不能超过每轮搜索/推送上限（{self._max_searches} 部）",
                }
            self._bucket_rules = normalized
            by_key = {b["key"]: b for b in self._bucket_rules}
            self._new_count = int(by_key.get("new", {}).get("count", self._new_count))
            self._recent_count = int(by_key.get("recent", {}).get("count", self._recent_count))
            self._classic_count = int(by_key.get("classic", {}).get("count", self._classic_count))
            self._random_count = int(by_key.get("random", {}).get("count", self._random_count))
        if "annual_dispatch_count" in payload:
            self._annual_dispatch_count = parsed_numbers["annual_dispatch_count"]
        if "annual_max_active_downloads" in payload:
            self._annual_max_active_downloads = parsed_numbers["annual_max_active_downloads"]
        if "all_library_enabled" in payload:
            self._all_library_enabled = bool(payload.get("all_library_enabled"))
        if "all_library_start_year" in payload:
            try:
                year = int(payload.get("all_library_start_year") or 1950)
            except (TypeError, ValueError):
                return {"success": False, "message": "全库随机起始年份必须是整数"}
            if not 1900 <= year <= 2100:
                return {"success": False, "message": "全库随机起始年份须在 1900–2100 之间"}
            self._all_library_start_year = year
        self.update_config(self._current_config())
        if "enabled" in payload:
            if not self._enabled:
                self.stop_service()
            else:
                self._annual_start()
            try:
                from app.scheduler import Scheduler
                Scheduler().update_plugin_job(self.__class__.__name__)
            except Exception as err:
                logger.warning(f"同步插件定时任务状态失败：{type(err).__name__}")
        delivery_warning = self._telegram_delivery_warning() if any(
            key in payload for key in ("source", "admins_override", "chat_id_override")
        ) else ""
        message = "插件设置已保存"
        if delivery_warning:
            message += f"；Telegram 暂不可用：{delivery_warning}"
        return {"success": True, "message": message, "warning": delivery_warning,
                "data": self._ui_status_data()}



    _yiyi_lib_cache_mtime: float = 0.0
    _yiyi_lib_cache_data: Optional[Dict[str, Any]] = None

    def _load_yiyi_library_data(self) -> Dict[str, Any]:
        lib_path = Path("/media/mp_guaxiao/.gddwd-bridge/yiyi-movie-library.json")
        if lib_path.is_file():
            try:
                st = lib_path.stat()
                if self._yiyi_lib_cache_data is not None and st.st_mtime == self._yiyi_lib_cache_mtime:
                    return self._yiyi_lib_cache_data
                data = json.loads(lib_path.read_text(encoding="utf-8"))
                self._yiyi_lib_cache_mtime = st.st_mtime
                self._yiyi_lib_cache_data = data
                return data
            except Exception as err:
                logger.debug(f"读取 YiYi 电影库快照失败：{err}")
        return {
            "updated_at": "",
            "total": 0,
            "movie_count": 0,
            "anime_movie_count": 0,
            "categories": [
                {"name": "外语电影", "group": "电影", "count": 0},
                {"name": "华语电影", "group": "电影", "count": 0},
                {"name": "日韩电影", "group": "电影", "count": 0},
                {"name": "演唱会", "group": "电影", "count": 0},
                {"name": "纪录片", "group": "电影", "count": 0},
                {"name": "动画电影", "group": "动漫电影", "count": 0},
            ],
            "items": [],
        }

    def _get_yiyi_library_summary(self) -> Dict[str, Any]:
        d = self._load_yiyi_library_data()
        return {
            "updated_at": d.get("updated_at") or "",
            "total": int(d.get("total") or 0),
            "movie_count": int(d.get("movie_count") or 0),
            "anime_movie_count": int(d.get("anime_movie_count") or 0),
            "categories": [c for c in (d.get("categories") or []) if int(c.get("count") or 0) > 0],
        }

    def _api_yiyi_library_query(self, payload: dict) -> dict:
        d = self._load_yiyi_library_data()
        category = str((payload or {}).get("category") or "all").strip()
        search = str((payload or {}).get("search") or "").strip().lower()
        sort_by = str((payload or {}).get("sort") or "release_desc").strip()
        try:
            page = max(1, int((payload or {}).get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = max(20, min(200, int((payload or {}).get("page_size") or 100)))
        except (TypeError, ValueError):
            page_size = 100

        items = list(d.get("items") or [])
        if category and category != "all":
            if category in ("电影", "动漫电影"):
                items = [x for x in items if x.get("group") == category]
            else:
                items = [x for x in items if x.get("category") == category]
        if search:
            items = [
                x for x in items
                if search in str(x.get("title") or "").lower()
                or search in str(x.get("file_name") or "").lower()
                or search == str(x.get("tmdb_id") or "")
            ]

        if sort_by == "release_asc":
            items.sort(key=lambda x: (str(x.get("release_date") or "9999-99-99"), str(x.get("title") or "")))
        elif sort_by == "size_desc":
            items.sort(key=lambda x: (-int(x.get("size_bytes") or 0), str(x.get("title") or "")))
        else:
            items.sort(key=lambda x: (str(x.get("release_date") or ""), int(x.get("year") or 0)), reverse=True)

        total = len(items)
        pages = max(1, (total + page_size - 1) // page_size)
        if page > pages:
            page = pages
        start = (page - 1) * page_size
        page_items = items[start : start + page_size]

        return {
            "success": True,
            "data": {
                "items": page_items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": pages,
                "summary": {
                    "updated_at": d.get("updated_at") or "",
                    "total": int(d.get("total") or 0),
                    "movie_count": int(d.get("movie_count") or 0),
                    "anime_movie_count": int(d.get("anime_movie_count") or 0),
                    "categories": [c for c in (d.get("categories") or []) if int(c.get("count") or 0) > 0],
                },
            },
        }

    def _api_requeue_unimported(self, payload: dict) -> dict:
        record_uid = str((payload or {}).get("record_uid") or "").strip()
        return self.reconcile_unimported_movies_job(record_uid=record_uid, manual=True)

    def reconcile_unimported_movies_job(self, record_uid: str = "", manual: bool = False) -> dict:
        """核查整理超过 24 小时仍未在 Emby/YiYi 入库的影片：已入库自动转绿，仍在暂存/下载中跳过，确认丢失则自动重新加入队列。"""
        import os as _os
        try:
            # 1. 先实时刷新 Emby/YiYi 核验，把其实已入库的直接更新掉
            try:
                self.verify_emby_ingested()
            except Exception:
                pass

            now_ts = time.time()
            cutoff_sec = 0 if manual else 86400
            pd_rows = self._load_download_history() or []
            arch_rows = []
            hist_db = Path(settings.CONFIG_PATH) / "plugins" / self.__class__.__name__ / "download_history.sqlite"
            if hist_db.is_file():
                try:
                    with closing(sqlite3.connect(str(hist_db), timeout=10)) as hcon:
                        for (pl,) in hcon.execute("SELECT payload FROM history_archive").fetchall():
                            try:
                                arch_rows.append(json.loads(pl))
                            except Exception:
                                pass
                except Exception:
                    pass

            by_uid = {}
            for r in arch_rows + pd_rows:
                if not isinstance(r, dict):
                    continue
                uid = str(r.get("record_uid") or f"{r.get('tmdb_id')}:{r.get('submitted_at')}")
                by_uid[uid] = r

            candidates = []
            for uid, r in by_uid.items():
                if record_uid and uid != record_uid:
                    continue
                if not r.get("organized_at") or r.get("emby_ingested_at"):
                    continue
                if not manual and int(r.get("auto_requeue_count") or 0) >= 1:
                    continue
                if not manual:
                    try:
                        org_dt = datetime.fromisoformat(str(r["organized_at"]).replace("Z", "+00:00"))
                        age = now_ts - org_dt.timestamp()
                        if age < cutoff_sec:
                            continue
                    except Exception:
                        continue
                candidates.append((uid, r))

            if not candidates:
                return {"success": True, "message": "核查完成：当前没有需要重新下载的未入库影片"}

            # 2. 检查当前活跃下载与本地暂存目录，避免重复下载正在传的影片
            active_tids = set()
            try:
                _, active_rows = self._active_download_snapshot()
                for ar in active_rows or []:
                    tid = str(ar.get("tmdb_id") or "").strip()
                    if tid:
                        active_tids.add(tid)
            except Exception:
                pass

            staging_text = ""
            staging_root = "/media/mp_guaxiao/movie"
            if _os.path.isdir(staging_root):
                try:
                    parts = []
                    for _rt, _ds, _fs in _os.walk(staging_root):
                        if _fs:
                            parts.append(_rt)
                            parts.extend(_fs)
                    staging_text = "\n".join(parts)
                except Exception:
                    pass

            queue = self._load_download_queue() or []
            queued_tids = {str(x.get("tmdb_id") or "") for x in queue if x.get("tmdb_id")}
            pushed = self.get_data(self._pushed_key)
            if pushed is None:
                pushed = []

            requeued_uids = set()
            requeued_tids = set()
            new_q_items = []
            skipped_local = 0
            now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

            for uid, r in candidates:
                tid = str(r.get("tmdb_id") or "").strip()
                if not tid:
                    continue
                if tid in active_tids or (staging_text and f"tmdb-{tid}" in staging_text):
                    skipped_local += 1
                    continue
                requeued_uids.add(uid)
                requeued_tids.add(tid)
                if tid not in queued_tids:
                    queued_tids.add(tid)
                    new_q_items.append({
                        "key": f"tmdb:{tid}",
                        "tmdb_id": int(tid) if tid.isdigit() else tid,
                        "title": r.get("title") or r.get("media_title") or "",
                        "year": str(r.get("year") or ""),
                        "source": "random",
                        "added_at": now_iso,
                        "retries": 0,
                        "note": "未入库核查自动补下" if not manual else "手动核查未入库重下",
                    })

            if new_q_items:
                queue = new_q_items + queue
                self.save_data(self._download_queue_key, queue)

            if requeued_tids:
                if isinstance(pushed, list):
                    pushed = [x for x in pushed if str(x) not in requeued_tids]
                elif isinstance(pushed, dict):
                    for tid in requeued_tids:
                        pushed.pop(tid, None)
                self.save_data(self._pushed_key, pushed)

                for row in pd_rows:
                    if str(row.get("tmdb_id") or "") in requeued_tids and not row.get("emby_ingested_at"):
                        row["auto_requeue_count"] = int(row.get("auto_requeue_count") or 0) + 1
                        row["status"] = "requeued"
                self.save_data(self._download_history_key, pd_rows)

                if hist_db.is_file():
                    try:
                        with closing(sqlite3.connect(str(hist_db), timeout=10)) as hcon:
                            for uid in requeued_uids:
                                r = by_uid[uid]
                                r["auto_requeue_count"] = int(r.get("auto_requeue_count") or 0) + 1
                                r["status"] = "requeued"
                                hcon.execute("UPDATE history_archive SET payload=? WHERE uid=?", (json.dumps(r, ensure_ascii=False), uid))
                            hcon.commit()
                    except Exception:
                        pass

            msg = f"未入库核查完成：重新加入队列 {len(new_q_items)} 部" + (f"，本地待传/下载中跳过 {skipped_local} 部" if skipped_local else "")
            self._append_plugin_log("入库自愈", msg)
            return {"success": True, "message": msg, "data": {"requeued": len(new_q_items), "skipped_local": skipped_local}}
        except Exception as err:
            logger.warning(f"未入库自愈巡检异常：{err}")
            return {"success": False, "message": f"核查异常：{err}"}

    def _api_ui_action(self, payload: dict = Body(default={})) -> dict:
        payload = dict(payload or {})
        if not self._valid_access_token(payload.pop("access_token", "")):
            return {"success": False, "locked": True, "message": "插件未解锁"}
        action = str(payload.get("action") or "")
        if action == "remove_queue":
            result = self._api_remove_queue(str(payload.get("key") or ""))
        elif action == "clear_queue":
            result = self._api_clear_queue(str(payload.get("source") or "all"))
        elif action == "recheck_no_resource":
            result = self._api_recheck_no_resource(payload.get("keys"), str(payload.get("source") or "all"), bypass_subtitle=bool(payload.get("bypass_subtitle")))
        elif action == "yiyi_library_query":
            return self._api_yiyi_library_query(payload)
        elif action == "requeue_unimported":
            result = self._api_requeue_unimported(payload)
        elif action == "remove_no_resource":
            result = self._api_remove_no_resource(payload.get("keys"))
        elif action == "subscribe_new_no_resource":
            result = self._api_subscribe_new_no_resource(payload)
        elif action == "remove_suppressed":
            result = self._api_remove_suppressed(str(payload.get("tmdb_id") or ""))
        elif action == "clear_suppressed":
            result = self._api_clear_suppressed()
        elif action == "toggle_auto_push":
            result = self._api_toggle_auto_push()
        elif action == "toggle_download_mode":
            result = self._api_toggle_download_mode()
        elif action in {"annual_dispatch_start", "annual_dispatch_pause", "annual_dispatch_now"}:
            if action == "annual_dispatch_pause":
                self._annual_dispatch_enabled = False
                self.update_config(self._current_config())
                self._append_plugin_log("年度下载", "手动暂停年度推送；候选名单保留")
                result = {"success": True, "message": "年度推送已暂停；候选仍保留在年度等候队列"}
            elif not self._enabled or self._disk_guard_blocks_new():
                self._append_plugin_log("年度下载", "启动或立即推送被拦截：插件已关闭或硬盘保护中", "warning")
                result = {"success": False, "message": "插件已关闭或硬盘保护中，无法推送新下载"}
            else:
                if action == "annual_dispatch_start":
                    self._annual_dispatch_enabled = True
                    self.update_config(self._current_config())
                if not self._annual_dispatch_enabled:
                    result = {"success": False, "message": "请先启动年度推送"}
                else:
                    threading.Thread(target=self.process_download_queue, daemon=True).start()
                    annual_active, _ = self._active_download_counts()
                    waiting = sum(item.get("source") == "annual" for item in self._load_download_queue())
                    self._append_plugin_log("年度下载", f"{'启动' if action == 'annual_dispatch_start' else '手动触发'}年度补位：候选 {waiting} 部，年度占用 {annual_active}/{self._annual_max_active_downloads}，每次最多新增 {self._annual_dispatch_count} 部")
                    result = {"success": True, "message":
                              f"已启动年度推送并立即尝试补位，最多新增 {self._annual_dispatch_count} 部；"
                              + ("当前无年度候选，后续入队时每分钟自动检查补位" if not waiting else
                                 f"年度下载已满 {annual_active}/{self._annual_max_active_downloads}，空位出现后继续"
                                 if annual_active >= self._annual_max_active_downloads
                                 else "后台逐部搜索 PT 资源并提交")}
        elif action == "check_update":
            return self._api_check_update()
        elif action == "upgrade_plugin":
            return self._api_upgrade_plugin()
        elif action == "catalog_query":
            return self._api_catalog_query(payload)
        elif action == "catalog_refresh_recent":
            return self._api_catalog_refresh_recent(payload)
        elif action == "catalog_sync_start":
            return self._api_catalog_sync_start(payload)
        elif action == "catalog_sync_cancel":
            return self._api_catalog_sync_cancel()
        elif action == "catalog_sync_status":
            return self._api_catalog_sync_status()
        elif action == "catalog_sync_emby":
            return self._api_catalog_sync_emby()
        elif action == "catalog_backup":
            return self._api_catalog_backup()
        elif action == "catalog_prune":
            return self._api_catalog_prune(payload)
        elif action == "catalog_clear":
            return self._api_catalog_clear()
        elif action == "catalog_refresh_years":
            return self._api_catalog_refresh_years(payload)
        elif action == "catalog_annual_charts":
            return self._api_catalog_annual_charts(payload)
        elif action == "catalog_queue_movies":
            return self._api_catalog_queue_movies(payload)
        elif action == "catalog_push_history_delete":
            return self._annual_control(payload,"delete")
        elif action == "catalog_resume_batch":
            return self._annual_control(payload,"resume")
        elif action == "catalog_push_history_clear":
            return self._annual_control(payload,"clear")
        elif action == "catalog_suppress_movie":
            return self._api_catalog_suppress_movie(payload)
        elif action == "telegram_test":
            if not self._telegram_enabled:
                return {"success": False, "message": "Telegram 通知开关已关闭，请先开启后再发送测试消息"}
            warning = self._telegram_delivery_warning()
            if warning:
                result = {"success": False, "message": warning}
            else:
                _, sent = self._send_telegram_direct(
                    title="✅ 电影插件 Telegram 测试",
                    text="机器人、通知频道与发送权限已验证。",
                    userid=self._telegram_target(),
                )
                result = {"success": bool(sent), "message":
                          "测试消息已发送到设置的频道" if sent else "发送失败，请检查机器人频道权限"}
        elif action == "run_once":
            result = self._api_run_once()
        elif action == "clear_cache":
            result = self._api_clear_cache()
        elif action == "clear_logs":
            source = str(payload.get("source") or "all")
            logs = self._load_plugin_logs()
            if source == "annual":
                retained = [item for item in logs if item.get("category") not in {"年度下载", "年度筛选"}]
            elif source == "random":
                retained = [item for item in logs if item.get("category") in {"年度下载", "年度筛选"}]
            else:
                retained = []
            self.save_data(self._plugin_logs_key, retained)
            result = {"success": True, "message": f"已清空 {len(logs) - len(retained)} 条{'年度' if source == 'annual' else '随机/插件' if source == 'random' else '插件'}日志"}
        elif action == "backfill_history":
            result = self._api_backfill_download_history()
        elif action == "disk_guard_check":
            self.disk_guard_tick(force_alert=False)
            result = {"success": True, "message": "硬盘保护检查完成"}
        elif action == "disk_guard_ack":
            result = self._ack_disk_guard(str(payload.get("incident_id") or ""))
        elif action == "disk_guard_resume":
            result = self._resume_disk_guard_waiting()
        elif action == "disk_usage_scan":
            scan = self._scan_disk_usage()
            result = {
                "success": bool(scan.get("success")),
                "message": (
                    f"扫描完成：已用 {scan.get('used_gb')}G，剩余 {scan.get('free_gb')}G"
                    if scan.get("success") else f"扫描失败：{scan.get('error')}"
                ),
            }
        elif action in {"monthly_save", "monthly_rescan", "monthly_start", "monthly_pause", "monthly_delete"}:
            result = self._api_monthly_action(action, payload)
        elif action in {"monthly_resource_scan", "monthly_batch_download"}:
            try:
                year, month = int(payload.get("year")), int(payload.get("month"))
                if not 1900 <= year <= datetime.now().year or not 0 <= month <= 12:
                    raise ValueError("invalid month")
                if action == "monthly_resource_scan":
                    result = {"success": False, "message": "已取消名单预查资源；请选择电影后点击下载，提交时才会搜索 PT 站"}
                else:
                    result = self._start_monthly_batch_download(
                        year, month, payload.get("selections"))
            except (TypeError, ValueError):
                result = {"success": False, "message": "年份、月份、评分或选择的资源无效"}
        else:
            result = {"success": False, "message": "未知操作"}
        result["data"] = self._ui_status_data()
        return result

    def get_dashboard(self, key: str, **kwargs):
        return None

    def _annual_start(self):
        with self._annual_start_lock:
            prior=getattr(self,"_annual_stop",None)
            if prior and not prior.is_set() and self._annual_worker.is_alive():
                return
            self._annual_stop=threading.Event()
            self._annual_worker=threading.Thread(target=self._annual_loop,args=(self._annual_stop,),
                daemon=True,name="SmartMoviePushAnnual")
            self._annual_worker.start()

    _annual_start_lock=threading.Lock()

    def stop_service(self):
        with self._annual_start_lock:
            if getattr(self,"_annual_stop",None):
                self._annual_stop.set()
        self._stop_custom_telegram_bot()
        if self._scheduler:
            try:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
            except Exception as err:
                logger.warning(f"停止智能电影推送临时调度器失败：{err}")
            finally:
                self._scheduler = None

    @staticmethod
    def _media_from_dict(data: dict) -> MediaInfo:
        media = MediaInfo()
        media.from_dict(data)
        return media

    @staticmethod
    def _release_date(media: MediaInfo):
        value = getattr(media, "release_date", None)
        if value:
            try:
                return datetime.fromisoformat(str(value)[:10]).date()
            except (TypeError, ValueError):
                pass
        year = getattr(media, "year", None)
        try:
            return datetime(int(year), 1, 1).date()
        except (TypeError, ValueError):
            return None

    def _load_monthly_tasks(self) -> list:
        value = self.get_data(self._monthly_tasks_key)
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def _monthly_task(self, task_id: str) -> Optional[dict]:
        return next((item for item in self._load_monthly_tasks() if item.get("id") == task_id), None)

    def _update_monthly_task(self, task_id: str, **changes) -> Optional[dict]:
        with self._monthly_tasks_lock:
            tasks = self._load_monthly_tasks()
            for item in tasks:
                if item.get("id") == task_id:
                    item.update(changes)
                    self.save_data(self._monthly_tasks_key, tasks)
                    return item
        return None

    def _monthly_task_summaries(self) -> list:
        return [{key: value for key, value in task.items() if key != "candidates"} | {
            "candidate_count": len(task.get("candidates") or []),
            "scan_key": task.get("scan_key") or self._monthly_scan_key(task),
        } for task in self._load_monthly_tasks()]

    @staticmethod
    def _monthly_scan_key(task: dict) -> str:
        key = f"{int(task['year']):04d}-{int(task['month']):02d}-{float(task['min_score']):g}"
        return f"{key}-v{int(task.get('min_votes') or 0)}" if int(task['month']) == 0 else key

    @staticmethod
    def _chinese_movie_title(detail: dict) -> str:
        """优先使用 TMDB 中文译名；没有译名就保留原名，不机器臆译。"""
        title = str(detail.get("title") or "").strip()
        if re.search(r"[\u4e00-\u9fff]", title):
            return title
        translations = (detail.get("translations") or {}).get("translations") or []
        for country in ("CN", "TW", "HK"):
            for translation in translations:
                if (translation.get("iso_639_1") == "zh"
                        and translation.get("iso_3166_1") == country):
                    translated = str((translation.get("data") or {}).get("title") or "").strip()
                    if re.search(r"[\u4e00-\u9fff]", translated):
                        return translated
        alternatives = (detail.get("alternative_titles") or {}).get("titles") or []
        for country in ("CN", "TW", "HK"):
            for alternative in alternatives:
                translated = str(alternative.get("title") or "").strip()
                if (alternative.get("iso_3166_1") == country
                        and re.search(r"[\u4e00-\u9fff]", translated)):
                    return translated
        return title or str(detail.get("original_title") or "")

    def _monthly_archive(self):
        connection = sqlite3.connect(str(self.get_data_path() / "monthly_scans.sqlite"), timeout=20)
        connection.execute("CREATE TABLE IF NOT EXISTS monthly_scans "
                           "(scan_key TEXT PRIMARY KEY, year INTEGER, month INTEGER, "
                           "min_score REAL, scanned_at TEXT, candidate_count INTEGER, "
                           "scan_count INTEGER NOT NULL DEFAULT 1)")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(monthly_scans)")}
        if "scan_count" not in columns:
            connection.execute("ALTER TABLE monthly_scans ADD COLUMN scan_count INTEGER NOT NULL DEFAULT 1")
            connection.commit()
        connection.execute("CREATE TABLE IF NOT EXISTS monthly_scan_movies "
                           "(scan_key TEXT NOT NULL, tmdb_id TEXT NOT NULL, release_date TEXT, "
                           "payload TEXT NOT NULL, PRIMARY KEY(scan_key, tmdb_id))")
        connection.execute("CREATE INDEX IF NOT EXISTS monthly_scan_movies_date "
                           "ON monthly_scan_movies(scan_key, release_date)")
        connection.execute("CREATE TABLE IF NOT EXISTS monthly_resource_cache "
                           "(month_key TEXT NOT NULL, tmdb_id TEXT NOT NULL, scope TEXT NOT NULL, "
                           "checked_at REAL NOT NULL, payload TEXT NOT NULL, "
                           "PRIMARY KEY(month_key, tmdb_id, scope))")
        return connection

    def _save_monthly_archive(self, task: dict, candidates: list, count_scan: bool = False) -> str:
        key = self._monthly_scan_key(task)
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                with db:
                    previous = db.execute("SELECT scan_count FROM monthly_scans WHERE scan_key=?", (key,)).fetchone()
                    scan_count = (int(previous[0]) + int(count_scan)) if previous else 1
                    db.execute("INSERT OR REPLACE INTO monthly_scans "
                               "(scan_key, year, month, min_score, scanned_at, candidate_count, scan_count) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (key, int(task["year"]), int(task["month"]), float(task["min_score"]),
                                str(task.get("scanned_at") or ""), len(candidates), scan_count))
                    db.execute("DELETE FROM monthly_scan_movies WHERE scan_key=?", (key,))
                    db.executemany("INSERT INTO monthly_scan_movies VALUES (?, ?, ?, ?)", [
                        (key, str(item["tmdb_id"]), str(item.get("release_date") or ""),
                         json.dumps(item, ensure_ascii=False, default=str)) for item in candidates
                    ])
        return key

    def _load_monthly_archive(self, key: str) -> Optional[dict]:
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                row = db.execute("SELECT year, month, min_score, scanned_at, candidate_count, scan_count "
                                 "FROM monthly_scans WHERE scan_key=?", (key,)).fetchone()
                if not row:
                    return None
                candidates = [json.loads(item[0]) for item in db.execute(
                    "SELECT payload FROM monthly_scan_movies WHERE scan_key=? "
                    "ORDER BY release_date, tmdb_id", (key,))]
        candidates.sort(key=lambda item: (
            -float(item.get("popularity") or (item.get("info") or {}).get("popularity") or 0),
            -int(item.get("vote_count") or (item.get("info") or {}).get("vote_count") or 0),
            -float(item.get("score") or 0), str(item.get("release_date") or "")))
        return {"scan_key": key, "year": row[0], "month": row[1], "min_score": row[2],
                "scanned_at": row[3], "candidate_count": row[4], "scan_count": row[5], "candidates": candidates,
                "scan_state": "complete"}

    def _load_monthly_archive_month(self, year: int, month: int) -> Optional[dict]:
        """同月不同评分的归档合并去重，最新一次扫描的资料优先。"""
        if not (1900 <= year <= datetime.now().year and 0 <= month <= 12):
            return None
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                keys = [row[0] for row in db.execute(
                    "SELECT scan_key FROM monthly_scans WHERE year=? AND month=? "
                    "ORDER BY scanned_at DESC, min_score ASC", (year, month))]
        if not keys:
            return None
        archives = [self._load_monthly_archive(key) for key in keys]
        archives = [archive for archive in archives if archive]
        movies = {}
        for archive in archives:
            for movie in archive["candidates"]:
                movies.setdefault(str(movie["tmdb_id"]), movie)
        candidates = sorted(movies.values(), key=lambda item: (
            -float(item.get("popularity") or (item.get("info") or {}).get("popularity") or 0),
            -int(item.get("vote_count") or (item.get("info") or {}).get("vote_count") or 0),
            -float(item.get("score") or 0), str(item.get("release_date") or "")))
        return {"year": year, "month": month, "scan_key": f"{year:04d}-{month:02d}",
                "min_score": min(archive["min_score"] for archive in archives),
                "scanned_at": archives[0]["scanned_at"],
                "scan_count": sum(archive["scan_count"] for archive in archives),
                "candidate_count": len(candidates), "candidates": candidates,
                "scan_state": "complete"}

    def _monthly_archive_summaries(self) -> list:
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                scans = db.execute("SELECT scan_key, year, month, min_score, scanned_at, "
                                   "candidate_count, scan_count FROM monthly_scans "
                                   "ORDER BY year DESC, month DESC, scanned_at DESC, min_score DESC").fetchall()
                days = db.execute("SELECT scan_key, release_date, COUNT(*) FROM monthly_scan_movies "
                                  "GROUP BY scan_key, release_date").fetchall()
                month_counts = db.execute(
                    "SELECT s.year, s.month, COUNT(DISTINCT m.tmdb_id) "
                    "FROM monthly_scans s JOIN monthly_scan_movies m ON m.scan_key=s.scan_key "
                    "GROUP BY s.year, s.month").fetchall()
        day_counts = {}
        for key, date, count in days:
            if date:
                day_counts.setdefault(key, {})[date] = count
        monthly_totals = {(year, month): count for year, month, count in month_counts}
        return [{"scan_key": key, "year": year, "month": month, "min_score": score,
                 "scanned_at": scanned_at, "candidate_count": count, "scan_count": scan_count,
                 "month_candidate_count": monthly_totals.get((year, month), count),
                 "days": day_counts.get(key, {})}
                for key, year, month, score, scanned_at, count, scan_count in scans]

    def _monthly_resource_scope(self) -> str:
        """站点选择变动时不复用旧的资源搜索结果。"""
        ids = sorted(int(site) for site in self._site_ids)
        # v2 不复用旧版本把馒头限流误判为“无资源”的缓存。
        return hashlib.sha256(json.dumps(["pt-api-v2", ids]).encode()).hexdigest()[:16]

    @staticmethod
    def _monthly_resource_rank(context: Context) -> int:
        text = f"{getattr(context.meta_info, 'resource_pix', '')} {context.torrent_info.title or ''}".lower()
        if re.search(r"\b(4320p|8k)\b", text):
            return 4320
        if re.search(r"\b(2160p|4k|uhd)\b", text):
            return 2160
        if re.search(r"\b(1080p|fullhd|fhd)\b", text):
            return 1080
        if re.search(r"\b720p\b", text):
            return 720
        if re.search(r"\b480p\b", text):
            return 480
        return 0

    def _monthly_resource_options(self, contexts: list) -> list:
        """SearchChain 已按 MoviePilot 规则过滤；同片只展示最高清的两个候选。"""
        ranked = sorted((ctx for ctx in contexts
                         if getattr(ctx, 'torrent_info', None)
                         and enough_seeders(ctx.torrent_info, self._min_seeders)), key=lambda ctx: (
            -self._monthly_resource_rank(ctx),
            -int(ctx.torrent_info.seeders or 0),
            -float(ctx.torrent_info.size or 0)))
        options, identities = [], set()
        for context in ranked:
            identity = self._torrent_identity(context)
            if identity in identities:
                continue
            identities.add(identity)
            torrent = context.torrent_info
            resolution = self._monthly_resource_rank(context)
            options.append({
                "id": identity, "title": str(torrent.title or "未知资源")[:250],
                "site": str(torrent.site_name or torrent.site or "未知站点"),
                "size_gb": round(float(torrent.size or 0) / (1024 ** 3), 2),
                "seeders": int(torrent.seeders or 0),
                "resolution": f"{resolution}P" if resolution else "未知",
            })
            if len(options) == 2:
                break
        return options

    def _remember_monthly_resource_contexts(self, year: int, month: int, movie_id: str,
                                            contexts: list, options: list) -> None:
        """短时保留已通过 MoviePilot 规则的上下文，批量提交可直接复用资源链接。"""
        selected = {option["id"] for option in options}
        now = time.time()
        scope = self._monthly_resource_scope()
        with self._monthly_resource_job_lock:
            cache = getattr(self, "_monthly_resource_contexts", {})
            cache = {key: value for key, value in cache.items()
                     if now - value[0] < 30 * 60 and value[1] == scope}
            for context in contexts:
                identity = self._torrent_identity(context)
                if identity in selected:
                    cache[(year, month, movie_id, identity)] = (now, scope, context)
            self._monthly_resource_contexts = cache

    def _cached_monthly_resource_context(self, year: int, month: int, movie_id: str,
                                         resource_id: str) -> Optional[Context]:
        with self._monthly_resource_job_lock:
            entry = getattr(self, "_monthly_resource_contexts", {}).get(
                (year, month, movie_id, resource_id))
        if not entry or time.time() - entry[0] >= 30 * 60 or entry[1] != self._monthly_resource_scope():
            return None
        return entry[2]

    def _load_monthly_resource_cache(self, year: int, month: int) -> dict:
        month_key = f"{year:04d}-{month:02d}"
        scope = self._monthly_resource_scope()
        fresh_after = time.time() - 24 * 3600
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                rows = db.execute(
                    "SELECT tmdb_id, checked_at, payload FROM monthly_resource_cache "
                    "WHERE month_key=? AND scope=?", (month_key, scope)).fetchall()
        # 空结果可能是站点临时不可用或识别延迟，不能像有效资源一样缓存一整天。
        empty_fresh_after = time.time() - 5 * 60
        result = {}
        for tmdb_id, checked_at, payload in rows:
            if checked_at < fresh_after:
                continue
            options = json.loads(payload)
            if options or checked_at >= empty_fresh_after:
                result[tmdb_id] = options
        return result

    def _save_monthly_resource_cache(self, year: int, month: int, tmdb_id: str, options: list) -> None:
        with self._monthly_archive_lock:
            with closing(self._monthly_archive()) as db:
                with db:
                    db.execute("INSERT OR REPLACE INTO monthly_resource_cache VALUES (?, ?, ?, ?, ?)", (
                        f"{year:04d}-{month:02d}", tmdb_id, self._monthly_resource_scope(),
                        time.time(), json.dumps(options, ensure_ascii=False)))

    def _start_monthly_resource_scan(self, year: int, month: int, minimum: float,
                                     force: bool = False, target_tmdb_id: str = "",
                                     target_tmdb_ids: list = None) -> dict:
        archive = self._load_monthly_archive_month(year, month)
        if not archive:
            return {"success": False, "message": "这个月尚无扫描名单"}
        if minimum < float(archive["min_score"]):
            return {"success": False, "message": f"保存名单最低为 {archive['min_score']} 分；降低评分需先重新扫描月份"}
        if target_tmdb_ids is not None and (not isinstance(target_tmdb_ids, list)
                                            or not 1 <= len(target_tmdb_ids) <= 1000):
            return {"success": False, "message": "每次请选择 1–1000 部电影重新匹配 PT 站"}
        target_ids = list(dict.fromkeys(
            [target_tmdb_id] if target_tmdb_id else [str(value) for value in (target_tmdb_ids or [])]))
        eligible_ids = {str(item.get("tmdb_id")) for item in archive["candidates"]
                        if float(item.get("score") or 0) >= minimum
                        or (month == 0 and "mainstream" in (item.get("categories") or []))}
        if target_ids and (not all(value.isdigit() for value in target_ids)
                           or any(value not in eligible_ids for value in target_ids)):
            return {"success": False, "message": "所选电影不在当前名单或评分范围内"}
        cached = self._load_monthly_resource_cache(year, month)
        if not self._monthly_resource_lock.acquire(blocking=False):
            with self._monthly_resource_job_lock:
                job = self._monthly_resource_job
                if (job.get("running") and job.get("year") == year and job.get("month") == month
                        and job.get("min_score") == minimum and job.get("scope") == self._monthly_resource_scope()):
                    if target_ids:
                        priority = job.setdefault("priority_ids", [])
                        for movie_id in target_ids:
                            if movie_id not in priority:
                                priority.append(movie_id)
                        job["target_tmdb_id"] = target_ids[0] if len(target_ids) == 1 else ""
                        job["message"] = f"已将 {len(target_ids)} 部电影加入优先重查，当前搜索结束后依次查询"
                        return {"success": True, "message": job["message"]}
                    return {"success": True, "message": "这个月份的资源查询正在继续"}
            return {"success": False, "message": "已有月份资源搜索在运行，请等完成后再启动另一轮"}
        candidates = [item for item in archive["candidates"] if float(item.get("score") or 0) >= minimum
                      or (month == 0 and "mainstream" in (item.get("categories") or []))]
        if target_ids:
            selected = set(target_ids)
            candidates = [item for item in candidates if str(item.get("tmdb_id")) in selected]
            if len(candidates) != len(selected):
                self._monthly_resource_lock.release()
                return {"success": False, "message": "所选电影不在当前年度名单或评分范围内"}
        candidates.sort(key=lambda item: (-int(item.get("vote_count") or 0),
                                          -float(item.get("score") or 0), str(item.get("tmdb_id"))))
        queued_ids = {str(item.get("tmdb_id")) for item in self._load_download_queue()}
        pending = candidates if force else [item for item in candidates
                   if str(item["tmdb_id"]) not in cached
                   or (str(item["tmdb_id"]) in queued_ids and not cached[str(item["tmdb_id"])])]
        batch = pending if month == 0 or target_ids else pending[:60]
        if not batch:
            self._monthly_resource_lock.release()
            return {"success": True, "message": "这个月份的资源已全部核对；如需重新搜索请点击重新查站点"}
        job = {"year": year, "month": month, "min_score": minimum, "scope": self._monthly_resource_scope(),
               "running": True, "done": 0, "total": len(batch), "found": 0, "errors": 0,
               "target_tmdb_id": target_ids[0] if len(target_ids) == 1 else "",
               "priority_ids": [], "message": "",
               "checked": len(candidates) - len(pending), "candidates": len(candidates),
               "started_at": datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds")}
        with self._monthly_resource_job_lock:
            self._monthly_resource_job = job
        try:
            threading.Thread(target=self._scan_monthly_resources,
                             args=(year, month, batch, force, target_ids), daemon=True).start()
        except Exception:
            self._monthly_resource_lock.release()
            raise
        return {"success": True, "message": f"后台开始核对 {len(batch)} 部电影的站点资源；匹配结果逐步显示"}

    _round_pt_budget: Optional[Dict[str, int]] = None

    def _request_mteam_torrents(self, site: dict, keyword: str, purpose: str = "random") -> list:
        budget = getattr(self, "_round_pt_budget", None)
        if isinstance(budget, dict) and purpose == "random":
            if budget.get("used", 0) >= budget.get("limit", 9999):
                return []
            budget["used"] = budget.get("used", 0) + 1
        """读取馒头 API，区分真实空结果与限流/接口错误。"""
        spider = MTorrentSpider(site)
        if not spider._apikey:
            raise PTSearchUnavailable("馒头站点没有配置 API Key")
        cls = type(self)
        with cls._pt_request_lock:
            now = time.monotonic()
            wall_now = time.time()
            try:
                stored_cooldown = float(self.get_data(self._pt_cooldown_key) or 0)
            except (TypeError, ValueError):
                stored_cooldown = 0
            if wall_now < stored_cooldown:
                wait_minutes = math.ceil((stored_cooldown - wall_now) / 60)
                raise PTSearchUnavailable(f"馒头接口仍在限流，请约 {wait_minutes} 分钟后重试")
            if now < cls._pt_cooldown_until:
                wait_minutes = math.ceil((cls._pt_cooldown_until - now) / 60)
                raise PTSearchUnavailable(f"馒头接口仍在限流，请约 {wait_minutes} 分钟后重试")
            # 真实站点限流由接口返回处理；年度后台单独限制其消耗。
            attempts = [stamp for stamp in (self.get_data(self._pt_request_log_key) or [])
                        if isinstance(stamp, (int, float)) and wall_now - 86400 < stamp <= wall_now]
            if self._pt_total_daily_limit > 0 and len(attempts) >= self._pt_total_daily_limit:
                if self._auto_push:
                    self._auto_push = False
                    try:
                        self.update_config(self._current_config())
                    except Exception:
                        pass
                    recover_at = self._pt_quota_status()["recover_at"]
                    self._mark_pt_limit_paused(len(attempts), self._pt_total_daily_limit, recover_at)
                    self._append_plugin_log(
                        "定时任务",
                        f"24 小时站点查询已达上限（{len(attempts)}/{self._pt_total_daily_limit}），已自动关闭「定时推送」开关（预计 {recover_at or '稍后'} 恢复）",
                        "warning",
                    )
                recover_at = self._pt_quota_status()["recover_at"]
                raise PTSearchUnavailable(
                    f"插件 24 小时站点查询已达上限（{len(attempts)}/{self._pt_total_daily_limit} 次），"
                    f"已自动暂停定时推送；预计 {recover_at or '稍后'} 恢复并自动重新开启"
                )
            annual_attempts = []
            if purpose == "annual":
                annual_attempts = [stamp for stamp in (self.get_data(self._pt_annual_request_log_key) or [])
                                   if isinstance(stamp, (int, float)) and wall_now - 86400 < stamp <= wall_now]
                if len(annual_attempts) >= self._pt_annual_daily_limit:
                    wait_minutes = math.ceil((annual_attempts[0] + 86400 - wall_now) / 60)
                    raise PTSearchUnavailable(f"年度后台搜索已用完本轮额度，请约 {wait_minutes} 分钟后重试")
            try:
                PTCoordinator().reserve()
            except PTCoordinatorError as err:
                raise PTSearchUnavailable(str(err)) from err
            stamp = time.time()
            attempts.append(stamp)
            self.save_data(self._pt_request_log_key, attempts)
            if purpose == "annual":
                annual_attempts.append(stamp)
                self.save_data(self._pt_annual_request_log_key, annual_attempts)
            response = None
            last_err = None
            for attempt in range(2):
                try:
                    response = RequestUtils(
                        headers={"Content-Type": "application/json",
                                 "User-Agent": str(spider._ua or "MoviePilot"),
                                 "x-api-key": spider._apikey},
                        proxies=spider._proxy, referer=f"{spider._domain}browse",
                        timeout=spider._timeout,
                    ).post_res(url=spider._searchurl,
                               json=spider._MTorrentSpider__get_params(keyword, MediaType.MOVIE, 0))
                    if response is not None:
                        break
                except Exception as err:
                    last_err = err
                if attempt == 0:
                    time.sleep(3)
            if response is None:
                self._pause_transient_pt_search()
                if last_err is not None:
                    raise PTSearchUnavailable(f"馒头接口连接异常：{type(last_err).__name__}，未缓存为无资源") from last_err
                raise PTSearchUnavailable("馒头接口连接失败，未缓存为无资源")
            if response.status_code != 200:
                if response.status_code == 429:
                    self.save_data(self._pt_cooldown_key, time.time() + 3600)
                elif 500 <= response.status_code < 600:
                    self._pause_transient_pt_search()
                raise PTSearchUnavailable(f"馒头接口 HTTP {response.status_code}，未缓存为无资源")
            try:
                payload = response.json()
            except ValueError as err:
                raise PTSearchUnavailable("馒头接口未返回有效 JSON，未缓存为无资源") from err
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                message = str(payload.get("message") or "接口未返回数据") if isinstance(payload, dict) else "接口未返回数据"
                if "頻繁" in message or "频繁" in message or str(payload.get("code")) == "4":
                    cls._pt_cooldown_until = time.monotonic() + 3600
                    self.save_data(self._pt_cooldown_key, time.time() + 3600)
                    try:
                        PTCoordinator().cool_down()
                    except PTCoordinatorError as err:
                        logger.warning(f"馒头共享限流状态保存失败：{err}")
                    raise PTSearchUnavailable("馒头接口请求过于频繁，已暂停站点查询 1 小时；不会标记为无资源")
                raise PTSearchUnavailable(f"馒头接口错误：{message[:100]}；未缓存为无资源")
            rows = data.get("data") or []
            if not isinstance(rows, list):
                raise PTSearchUnavailable("馒头接口资源格式异常，未缓存为无资源")
            # 馒头有些种子的 status 为 null；MoviePilot 原解析器会在 .get 处崩溃。
            rows = [{**row, "status": row.get("status") or {}}
                    for row in rows if isinstance(row, dict)]
            try:
                parsed = spider._MTorrentSpider__parse_result(rows)
            except Exception as err:
                raise PTSearchUnavailable(f"馒头资源解析失败：{type(err).__name__}，未缓存为无资源") from err
            return [self._build_torrent_info(site, row) for row in parsed]

    @staticmethod
    def _build_torrent_info(site: dict, row: dict) -> TorrentInfo:
        """兼容 MoviePilot v2 与 v3 的 TorrentInfo 构造，过滤未知字段并映射 imdbid。"""
        merged = {
            "site": site.get("id"),
            "site_name": site.get("name"),
            "site_cookie": site.get("cookie"),
            "site_ua": site.get("ua"),
            "site_proxy": site.get("proxy"),
            "site_order": site.get("pri"),
            "site_downloader": site.get("downloader"),
            **(row if isinstance(row, dict) else {}),
        }
        valid_fields = (
            getattr(TorrentInfo, "__dataclass_fields__", None)
            or getattr(TorrentInfo, "model_fields", None)
            or getattr(TorrentInfo, "__fields__", None)
        )
        if valid_fields:
            if "imdbid" in merged and "imdbid" not in valid_fields:
                imdb_val = str(merged.pop("imdbid") or "").strip()
                if imdb_val and "media_id" in valid_fields and not merged.get("media_id"):
                    merged["media_id"] = imdb_val
                    if "media_source" in valid_fields and not merged.get("media_source"):
                        try:
                            from app.schemas.types import MediaSource
                            merged["media_source"] = MediaSource.IMDb
                        except Exception:
                            pass
            merged = {k: v for k, v in merged.items() if k in valid_fields}
        return TorrentInfo(**merged)

    def _pause_transient_pt_search(self) -> None:
        """Briefly pause both queues after an upstream outage, without marking films absent."""
        try:
            previous = float(self.get_data(self._pt_cooldown_key) or 0)
        except (TypeError, ValueError):
            previous = 0
        self.save_data(self._pt_cooldown_key,
                       transient_cooldown_until(previous, time.time()))

    @staticmethod
    def _torrent_identity_conflict(media: MediaInfo, context: Context) -> Optional[str]:
        """Reject a one-year fallback when the subtitle names a different Chinese movie."""
        torrent = getattr(context, "torrent_info", None)
        meta = getattr(context, "meta_info", None)
        if not torrent or not meta:
            return None
        try:
            media_year = int(str(media.year or "")[:4])
            torrent_year = int(str(getattr(meta, "year", "") or "")[:4])
        except (TypeError, ValueError):
            return None
        if abs(media_year - torrent_year) != 1:
            return None

        description = str(getattr(torrent, "description", "") or "").strip()
        if not description or not any(marker in description for marker in ("导演", "主演", "又名", "/")):
            return None
        lead = re.split(r"[【|/\n\r]", description, maxsplit=1)[0].strip()
        lead_cn = "".join(re.findall(r"[\u4e00-\u9fff]", lead))
        if not 2 <= len(lead_cn) <= 20:
            return None

        known_titles = {
            "".join(re.findall(r"[\u4e00-\u9fff]", str(value or "")))
            for value in (
                media.title,
                media.original_title,
                *(media.names or []),
            )
        } - {""}
        if any(title in lead_cn or lead_cn in title for title in known_titles):
            return None
        return f"副标题片名“{lead}”不属于目标影片 {media.title_year}"

    def _search_site_contexts(self, tmdb_id: int, keyword_index: Optional[int] = None,
                              purpose: str = "random") -> list:
        """沿用 MoviePilot 的过滤与精确匹配；队列每轮只查一个片名以节省站点额度。"""
        return self._search_outcome(tmdb_id, keyword_index=keyword_index,
                                    purpose=purpose).contexts

    @staticmethod
    def _compat_recognize_movie(chain: SearchChain, tmdb_id: int):
        """兼容 MoviePilot v2 (tmdbid=...) 与 v3 (media_source=MediaSource.TMDB, media_id=...)。"""
        try:
            from app.schemas.types import MediaSource
            return chain.recognize_media(
                media_source=MediaSource.TMDB,
                media_id=str(tmdb_id),
                mtype=MediaType.MOVIE,
            )
        except (ImportError, TypeError):
            return chain.recognize_media(tmdbid=int(tmdb_id), mtype=MediaType.MOVIE)

    @staticmethod
    def _compat_parse_search_result(chain: SearchChain, torrents, mediainfo, rule_groups=None):
        """兼容 MoviePilot v2 (_SearchChain__parse_result) 与 v3 (_parse_result)。"""
        parser = getattr(chain, "_parse_result", None) or getattr(chain, "_SearchChain__parse_result", None)
        if not parser:
            raise AttributeError("SearchChain 缺少 _parse_result / _SearchChain__parse_result")
        return parser(torrents=torrents, mediainfo=mediainfo, rule_groups=rule_groups)

    @staticmethod
    def _compat_search_movie_by_id(tmdb_id: int, sites: list):
        """兼容 MoviePilot v2 (tmdbid=...) 与 v3 (media_source=MediaSource.TMDB, media_id=...)。"""
        chain = SearchChain()
        try:
            from app.schemas.types import MediaSource
            return chain.search_by_id(
                media_source=MediaSource.TMDB,
                media_id=str(tmdb_id),
                mtype=MediaType.MOVIE,
                sites=sites,
                cache_local=False,
            ) or []
        except (ImportError, TypeError):
            return chain.search_by_id(
                tmdbid=int(tmdb_id),
                mtype=MediaType.MOVIE,
                sites=sites,
                cache_local=False,
            ) or []

    def _fallback_no_subtitle_contexts(
        self,
        media: MediaInfo,
        torrents: List[Any],
        force_bypass: bool = False,
    ) -> Tuple[List[Context], str]:
        """仅当 MP 规则未命中中字资源时，对 3 类无需字幕特例（无对白/默片、纯华语片、演唱会/演奏会）放行高画质种子；保留 4K 优先与排除 3D/枪版/原盘。"""
        if not torrents:
            return [], ""
        row = None
        try:
            if getattr(media, "tmdb_id", None):
                row = self._get_catalog_db().get_movie_by_tmdb_id(int(media.tmdb_id))
        except Exception:
            row = None
        countries = str((row or {}).get("countries") or "")
        title_str = str(getattr(media, "title", "") or (row or {}).get("title") or "")
        orig_lang = str(getattr(media, "original_language", "") or "").strip().lower()

        # 纯华语片：豆瓣地区含华语，且 TMDB 原语言不是外语（避免中外合拍外语片被误放行）
        has_cn_region = any(k in countries for k in ("中国大陆", "中国香港", "中国台湾", "华语"))
        is_chinese = has_cn_region and (orig_lang in ("", "zh", "cn", "yue", "cmn"))
        # 仅限明确演唱会/音乐会/演奏会（不再按豆瓣「音乐/歌舞」类型宽泛放行，避免误放《爱乐之城》等剧情片）
        is_concert = any(k in title_str for k in ("演唱会", "音乐会", "演奏会"))

        silent_kws = ("无对白", "默片", "不需字幕", "无需字幕", "无台词")
        bad_kws = (
            "bdmv", ".iso", "complete bluray", "bluray iso",
            " 3d ", ".3d.", "hsbs", "sbs", "hou", "half-sbs",
            "hdcam", ".cam.", " cam ", "hdts", ".ts.", "telecine", "dvdscr", "tc.",
        )
        candidates: List[Tuple[int, int, Context]] = []
        reason = ""
        for t in torrents:
            t_title = str(getattr(t, "title", "") or "")
            t_desc = str(getattr(t, "description", "") or "")
            combined = f"{t_title} {t_desc}"
            low = f" {t_title.lower()} "

            if any(bad in low for bad in bad_kws):
                continue
            is_4k = any(q in low for q in ("2160p", "4k", "uhd"))
            is_1080p = "1080p" in low
            if not (is_4k or is_1080p):
                continue

            is_silent_torrent = any(k in combined for k in silent_kws)
            if not (force_bypass or is_silent_torrent or is_chinese or is_concert):
                continue

            if not reason:
                reason = (
                    "手动免中字直下" if force_bypass else
                    "无对白/默片免字幕" if is_silent_torrent else
                    "纯华语电影免中字" if is_chinese else
                    "演唱会/演奏会免字幕"
                )
            meta = MetaInfo(t_title, subtitle=t_desc)
            ctx = Context(meta_info=meta, media_info=media, torrent_info=t)
            seeders = int(getattr(t, "seeders", 0) or 0)
            # 严格 4K 优先（res_tier=2），其次 1080p（res_tier=1），同分辨率按做种人数降序
            res_tier = 2 if is_4k else 1
            candidates.append((res_tier, seeders, ctx))

        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [c for _, _, c in candidates], reason

    def _search_outcome(self, tmdb_id: int, keyword_index: Optional[int] = None,
                        purpose: str = "random", bypass_subtitle: bool = False) -> "SearchOutcome":
        """搜索并返回分类结果，区分「站点无种子」与「被过滤规则拒绝」。

        使用 MoviePilot 规则匹配后再检查做种人数；不绕过规则组降级。
        """
        indexers, selected_site_ids = self._site_indexers_for_search()
        if not selected_site_ids:
            raise PTSearchUnavailable(f"所选站点 {self._site_ids} 未启用或不可用，未标记为无资源")
        site_names = " / ".join(str(indexers[sid].get("name") or sid) for sid in selected_site_ids if sid in indexers) or str(selected_site_ids)
        self._active_search_probe = {
            "tmdb_id": str(tmdb_id),
            "sites": site_names,
            "purpose": purpose,
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            return self._search_outcome_inner(tmdb_id, indexers, selected_site_ids, keyword_index=keyword_index, purpose=purpose, bypass_subtitle=bypass_subtitle)
        finally:
            if (self._active_search_probe or {}).get("tmdb_id") == str(tmdb_id):
                self._active_search_probe = None

    def _search_outcome_inner(self, tmdb_id: int, indexers: dict, selected_site_ids: list,
                              keyword_index: Optional[int] = None, purpose: str = "random", bypass_subtitle: bool = False) -> "SearchOutcome":
        mteam = [indexers[sid] for sid in selected_site_ids
                 if sid in indexers and indexers[sid].get("parser") == "mTorrent"]
        other_sites = [sid for sid in selected_site_ids if sid not in {site["id"] for site in mteam}]
        chain = SearchChain()
        media = self._compat_recognize_movie(chain, int(tmdb_id))
        if not media:
            return SearchOutcome([], 0, 0, miss_policy.TRANSIENT, f"TMDB {tmdb_id} 媒体信息识别失败")

        raw_total = 0
        matched_total = 0
        contexts = []

        def run_rule_groups(rule_groups):
            """按指定规则组搜索；返回 (原始数, 匹配数, contexts)。"""
            raw = 0
            matched = 0
            found = []
            if mteam:
                imdb_id = str(getattr(media, "imdb_id", "") or "").strip()
                has_imdb = bool(re.match(r"^tt\d+$", imdb_id))
                title_keywords = list(dict.fromkeys(str(value).strip() for value in
                                                    (media.en_title, media.original_title, media.title)
                                                    if value and str(value).strip()))
                title_keywords = list({value.casefold(): value for value in reversed(title_keywords)}.values())[::-1]
                keywords = ([imdb_id] if has_imdb else []) + title_keywords
                if keyword_index is not None and keywords:
                    keywords = [keywords[keyword_index % len(keywords)]]
                else:
                    # 仅搜 1 次（有 IMDb ID 直接按 IMDb 精确检索，无 IMDb ID 才用片名），不再做无意义的二次片名补搜，确保每部电影最多消耗 1 次站点额度。
                    keywords = keywords[:1]
                for site in mteam:
                    for keyword in keywords:
                        budget = getattr(self, "_round_pt_budget", None)
                        if isinstance(budget, dict) and purpose == "random" and budget.get("used", 0) >= budget.get("limit", 9999):
                            break
                        torrents = self._request_mteam_torrents(site, keyword, purpose=purpose)
                        raw += len(torrents or [])
                        if not torrents:
                            continue
                        parsed = self._compat_parse_search_result(
                            chain, torrents=torrents, mediainfo=media, rule_groups=rule_groups)
                        matched += len(parsed or [])
                        if parsed:
                            found.extend(parsed)
                            break
                        # MP 全局规则未命中时，对无需字幕特例（默片/华语/音乐会）或手动免中字直下启用兜底（0 额外 PT 查询）
                        fb_contexts, fb_reason = self._fallback_no_subtitle_contexts(
                            media, torrents, force_bypass=bypass_subtitle
                        )
                        if fb_contexts:
                            matched += len(fb_contexts)
                            found.extend(fb_contexts)
                            self._append_plugin_log(
                                "免中字特例命中",
                                f"{media.title_year}：{fb_reason}，放行 {len(fb_contexts)} 个高画质候选种子",
                            )
                            break
                        # IMDb 精确检索已返回该片种子但均被过滤规则拒绝，不必再额外消耗片名检索额度。
                        if has_imdb and keyword == imdb_id:
                            break
            if other_sites:
                extra = self._compat_search_movie_by_id(int(tmdb_id), other_sites)
                raw += len(extra)
                matched += len(extra)
                found.extend(extra)
            return raw, matched, found

        rule_groups = None
        try:
            raw_total, matched_total, found = run_rule_groups(rule_groups)
        except PTSearchUnavailable:
            raise
        except Exception as err:
            raise PTSearchUnavailable(f"站点搜索失败：{type(err).__name__}：{str(err)[:120]}") from err

        validated = []
        low_seeders = 0
        conflict_reasons = []
        for context in found:
            conflict = self._torrent_identity_conflict(media, context)
            if conflict:
                torrent = getattr(context, "torrent_info", None)
                conflict_reasons.append(str(conflict))
                logger.warning(
                    f"SmartMoviePush 拦截疑似同名错片：{conflict}；"
                    f"资源：{getattr(torrent, 'title', '未知资源')}"
                )
                continue
            if not enough_seeders(getattr(context, "torrent_info", None), self._min_seeders):
                low_seeders += 1
                continue
            validated.append(context)

        if validated:
            kind, detail = "", ""
        else:
            if low_seeders:
                kind = miss_policy.FILTERED
                detail = f"种子做种人数不足 {self._min_seeders} 人或站点未提供人数（{low_seeders} 个）"
            elif conflict_reasons:
                kind = miss_policy.FILTERED
                detail = f"疑似同名/译名冲突拦截（{len(conflict_reasons)} 个）：{conflict_reasons[0]}"
            else:
                kind = miss_policy.classify(raw_total, matched_total) or (
                    miss_policy.FILTERED if raw_total > 0 else miss_policy.NO_RELEASE
                )
                detail = ("站点没有该片资源" if kind == miss_policy.NO_RELEASE
                          else "站点有资源但被过滤规则拒绝" if kind == miss_policy.FILTERED
                          else "")
        return SearchOutcome(validated, raw_total, matched_total, kind, detail)

    def _scan_monthly_resources(self, year: int, month: int, candidates: list, force: bool,
                                target_tmdb_ids: list = None) -> None:
        try:
            cached = {} if force else self._load_monthly_resource_cache(year, month)
            library = self._library_snapshot_for_scan()
            downloaded = {str(item.get("tmdb_id")) for item in self._load_stats_history()
                          if item.get("status") != "identity_conflict"}
            queued = {str(item.get("tmdb_id")) for item in self._load_download_queue()}
            remaining = {str(item["tmdb_id"]): item for item in candidates}
            ordered_ids = list(remaining)
            while remaining or self._monthly_resource_job.get("priority_ids"):
                with self._monthly_resource_job_lock:
                    priority = self._monthly_resource_job.get("priority_ids") or []
                    if priority:
                        priority_id = priority.pop(0)
                        item = remaining.pop(priority_id, None)
                        if item is None:
                            archive = self._load_monthly_archive_month(year, month)
                            item = next((entry for entry in (archive or {}).get("candidates", [])
                                         if str(entry.get("tmdb_id")) == priority_id), None)
                            if item:
                                self._monthly_resource_job["total"] += 1
                        diagnostic = True
                    else:
                        while ordered_ids and ordered_ids[0] not in remaining:
                            ordered_ids.pop(0)
                        if not ordered_ids:
                            break
                        item = remaining.pop(ordered_ids.pop(0))
                        diagnostic = bool(target_tmdb_ids)
                if not item:
                    continue
                tmdb_id = str(item["tmdb_id"])
                options = None if diagnostic else cached.get(tmdb_id)
                if tmdb_id in queued and not options:
                    options = None
                try:
                    if options is None:
                        if (library and tmdb_id in library["tmdb_ids"]) or tmdb_id in downloaded:
                            options = []
                            if diagnostic:
                                self._monthly_resource_job["message"] = f"{item.get('title') or tmdb_id} 已在媒体库或本插件下载记录中，不重复找资源"
                        else:
                            contexts = self._search_site_contexts(int(tmdb_id))
                            options = self._monthly_resource_options(contexts)
                            self._remember_monthly_resource_contexts(year, month, tmdb_id, contexts, options)
                            if diagnostic:
                                name = item.get("display_title") or item.get("title") or tmdb_id
                                self._monthly_resource_job["message"] = (
                                    f"{name}：MoviePilot 在所选站点返回 {len(contexts)} 条规则匹配资源，展示 {len(options)} 条")
                                self._append_plugin_log("资源查询", f"TMDB {tmdb_id} {self._monthly_resource_job['message']}；站点 {self._site_ids}")
                        self._save_monthly_resource_cache(year, month, tmdb_id, options)
                    with self._monthly_resource_job_lock:
                        self._monthly_resource_job["found"] += bool(options)
                except PTSearchUnavailable as err:
                    self._monthly_resource_job["message"] = str(err)
                    self._append_plugin_log("资源查询", f"TMDB {tmdb_id}：{err}", "error")
                    with self._monthly_resource_job_lock:
                        self._monthly_resource_job["errors"] += 1
                    break
                except Exception as err:
                    logger.warning(f"月份资源核对 {tmdb_id} 失败：{err}")
                    if diagnostic:
                        self._monthly_resource_job["message"] = f"TMDB {tmdb_id} 单片资源查询失败：{type(err).__name__}：{str(err)[:120]}"
                        self._append_plugin_log("资源查询", self._monthly_resource_job["message"], "error")
                    with self._monthly_resource_job_lock:
                        self._monthly_resource_job["errors"] += 1
                finally:
                    with self._monthly_resource_job_lock:
                        self._monthly_resource_job["done"] += 1
        finally:
            with self._monthly_resource_job_lock:
                self._monthly_resource_job["running"] = False
                self._monthly_resource_lock.release()

    def _start_monthly_batch_download(self, year: int, month: int, selections: list) -> dict:
        """只保存选中的电影；下载时与随机任务共用 MoviePilot 站点搜索。"""
        if not self._enabled or self._disk_guard_blocks_new():
            return {"success": False, "message": "插件或硬盘保护已停止新增下载"}
        if not isinstance(selections, list) or not 1 <= len(selections) <= 1000:
            return {"success": False, "message": "每次请选择 1–1000 部电影"}
        archive = self._load_monthly_archive_month(year, month)
        if not archive:
            return {"success": False, "message": "月份名单不存在"}
        movies = {str(item["tmdb_id"]): item for item in archive["candidates"]}
        validated, seen = [], set()
        for choice in selections:
            movie_id = str(choice.get("tmdb_id") or "") if isinstance(choice, dict) else ""
            resource_id = str(choice.get("resource_id") or "") if isinstance(choice, dict) else ""
            if movie_id in seen or movie_id not in movies or resource_id:
                return {"success": False, "message": "选择中包含重复、无效影片或旧版预查资源，请刷新名单后重试"}
            seen.add(movie_id)
            validated.append((movies[movie_id], ""))
        if not self._monthly_batch_lock.acquire(blocking=False):
            return {"success": False, "message": "上一次批量下载还在提交中"}
        self._monthly_batch_job = {"running": True, "total": len(validated), "done": 0,
                                   "submitted": 0, "queued": 0, "skipped": 0, "errors": 0,
                                   "year": year, "month": month, "message": ""}
        try:
            threading.Thread(target=self._run_monthly_batch_download,
                             args=(year, month, validated), daemon=True).start()
        except Exception:
            self._monthly_batch_lock.release()
            raise
        return {"success": True, "message": f"正在登记选中的 {len(validated)} 部；已有下载或等候的影片会跳过，首页开启年度推送后才会搜索并提交"}

    def _run_monthly_batch_download(self, year: int, month: int, validated: list) -> None:
        try:
            plugin_ids = {str(item.get("tmdb_id")) for item in self._load_stats_history()
                          if item.get("status") != "identity_conflict"}
            library = self._library_snapshot_for_scan(force=True)
            if not library:
                self._monthly_batch_job["errors"] = len(validated)
                self._monthly_batch_job["done"] = len(validated)
                self._append_plugin_log("月份下载", "Emby 目录暂不可核对，未提交下载；请稍后重试", "error")
                return
            # 勾选操作只登记候选；搜索 PT 和提交种子由共享补位器在空位出现时处理。
            # 这样 20 部可立即显示为等候，而不是每搜完一部才出现一条。
            with self._queue_lock:
                try:
                    active_torrents = DownloadChain().downloading() or []
                except Exception as err:
                    self._monthly_batch_job["errors"] = len(validated)
                    self._monthly_batch_job["done"] = len(validated)
                    self._monthly_batch_job["message"] = f"无法核对 MoviePilot 正在下载任务：{type(err).__name__}"
                    return
                active_ids = self._mp_active_movie_ids(active_torrents)
                queue = self._load_download_queue()
                new_entries = []
                queued_ids = {str(entry.get("tmdb_id")) for entry in queue}
                no_resource_ids = {str(entry.get("tmdb_id")) for entry in self._load_no_resource()}
                duplicates = 0
                for item, _ in validated:
                    movie_id = str(item["tmdb_id"])
                    try:
                        if not self._enabled or self._disk_guard_blocks_new():
                            self._monthly_batch_job["skipped"] += 1
                        elif movie_id in plugin_ids or movie_id in library["tmdb_ids"] or movie_id in active_ids:
                            self._monthly_batch_job["skipped"] += 1
                        elif movie_id in queued_ids or movie_id in no_resource_ids:
                            # 随机队列已经负责下载，不复制到年度队列。
                            duplicates += 1
                            self._monthly_batch_job["skipped"] += 1
                        else:
                            media = MediaInfo(tmdb_info=item["info"])
                            new_entries.append({
                                "key": hashlib.sha1(f"{movie_id}|{datetime.now().isoformat()}".encode()).hexdigest()[:12],
                                "tmdb_id": media.tmdb_id, "title": media.title_year,
                                "source": "annual", "torrent_identity": "",
                                "channel": None, "userid": None,
                                "created_at": datetime.now().isoformat(timespec="seconds"),
                                "attempts": 0,
                            })
                            queued_ids.add(movie_id)
                            self._monthly_batch_job["queued"] += 1
                    except Exception as err:
                        self._monthly_batch_job["errors"] += 1
                        self._report_error("年度候选", f"年度候选登记 {movie_id} 失败：{err}", exc_info=True)
                    finally:
                        self._monthly_batch_job["done"] += 1
                if self._monthly_batch_job["queued"]:
                    # 手动勾选的年度候选优先于自动随机队列补位；旧年度顺序不变。
                    ordered = ([entry for entry in queue if entry.get("source") == "annual"]
                               + new_entries
                               + [entry for entry in queue if entry.get("source") != "annual"])
                    self.save_data(self._download_queue_key, ordered)
                self._monthly_batch_job["message"] = (
                    f"已登记 {self._monthly_batch_job['queued']} 部；{duplicates} 部已在随机/年度等候队列，"
                    f"当前年度下载 {self._active_download_counts(active_torrents)[0]}/{self._annual_max_active_downloads}；首页开启年度推送后再搜索资源")
            self._append_plugin_log("月份下载", self._monthly_batch_job["message"])
        finally:
            self._monthly_batch_job["running"] = False
            self._monthly_batch_lock.release()

    def _archive_existing_monthly_scans(self) -> None:
        """升级时先归档旧名单，再在后台补齐中文资料，不阻塞插件启动。"""
        try:
            localized_tmdb = TmdbApi(language="zh-CN")
            for task in self._load_monthly_tasks():
                if task.get("scan_state") != "complete":
                    continue
                candidates = list(task.get("candidates") or [])
                key = self._monthly_scan_key(task)
                if not self._load_monthly_archive(key):
                    self._save_monthly_archive(task, candidates)
                changed = False
                for item in candidates:
                    info = item.get("info") or {}
                    item["original_title"] = item.get("original_title") or info.get("original_title") or ""
                    item["vote_count"] = int(item.get("vote_count") or info.get("vote_count") or 0)
                    item["popularity"] = float(item.get("popularity") or info.get("popularity") or 0)
                    if item.get("localization_version") == 2:
                        continue
                    try:
                        detail = localized_tmdb.get_info(MediaType.MOVIE, int(item["tmdb_id"]))
                        if not detail:
                            continue
                        item["display_title"] = self._chinese_movie_title(detail) or item.get("title")
                        item["original_title"] = detail.get("original_title") or item["original_title"]
                        item["poster_path"] = detail.get("poster_path") or item.get("poster_path")
                        item["info"] = {**(item.get("info") or {}),
                                        "title": item["display_title"],
                                        "poster_path": item["poster_path"]}
                        item["localized"] = True
                        item["localization_version"] = 2
                        changed = True
                    except Exception as err:
                        logger.warning(f"月份电影 {item.get('tmdb_id')} 中文资料暂不可用：{type(err).__name__}")
                candidates.sort(key=lambda item: (
                    -float(item.get("popularity") or 0), -int(item.get("vote_count") or 0),
                    -float(item.get("score") or 0), str(item.get("release_date") or "")))
                if changed or any("popularity" not in item for item in task.get("candidates") or []):
                    self._save_monthly_archive(task, candidates)
                    self._update_monthly_task(str(task["id"]), candidates=candidates, scan_key=key)
        except Exception as err:
            self._report_error("月份筛选", f"迁移月份名单归档失败：{type(err).__name__}：{err}")

    def _scan_monthly_task(self, task_id: str) -> None:
        """按首映年或月翻页，使用 TMDB 中文发现结果建立候选名单。"""
        # 同时建立多个任务时排队扫描，避免其余任务被误标成失败。
        self._monthly_scan_lock.acquire()
        task = self._monthly_task(task_id)
        try:
            if not task:
                return
            self._update_monthly_task(task_id, scan_state="running", scan_error="")
            year, month, minimum = int(task["year"]), int(task["month"]), float(task["min_score"])
            min_votes = int(task.get("min_votes") or 0) if month == 0 else 0
            module = ModuleManager().get_running_module("TheMovieDbModule")
            if not module or not getattr(module, "tmdb", None):
                raise RuntimeError("MoviePilot 的 TMDB 模块尚未就绪")
            # MoviePilot 的 TMDB 客户端会在 URL 尾部自动追加 language；请求参数中重复传入
            # language 会使 TMDB 返回 Invalid parameters。独立客户端确保中文资料。
            discover = TmdbApi(language="zh-CN").discover
            results = {}
            pages_done = 0
            examined = 0

            def scan_window(scan_month: int, first: int, last: int, profile: str) -> None:
                nonlocal pages_done, examined
                page = 1
                while page <= (2 if profile == "mainstream" else 500):
                    current = self._monthly_task(task_id)
                    if not current or (current["year"], current["month"], current["min_score"]) != (year, month, minimum):
                        raise RuntimeError("任务设置已改变，取消旧扫描")
                    params = {
                        "sort_by": "popularity.desc" if profile == "mainstream" else "vote_count.desc",
                        "include_adult": False, "include_video": False,
                        "primary_release_date.gte": f"{year:04d}-{scan_month:02d}-{first:02d}",
                        "primary_release_date.lte": f"{year:04d}-{scan_month:02d}-{last:02d}",
                        "page": page,
                    }
                    if profile == "mainstream":
                        params["vote_count.gte"] = max(20, min_votes // 2)
                    else:
                        params["vote_average.gte"] = minimum
                        if min_votes:
                            params["vote_count.gte"] = min_votes
                    try:
                        response = discover._request_obj(
                            discover._urls["movies"], urlencode(params), key=None, call_cached=False)
                    except Exception as err:
                        raise RuntimeError(
                            f"TMDB {year} 年 {scan_month} 月 {first}–{last} 日"
                            f"（{profile}，第 {page} 页）查询失败：{err}") from err
                    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
                        raise RuntimeError(f"TMDB 第 {page} 页未返回有效结果，扫描未完成")
                    raw = response["results"]
                    total_pages = int(response.get("total_pages") or 0)
                    if profile != "mainstream" and total_pages > 500:
                        if first == last:
                            raise RuntimeError(f"{first} 日超过 TMDB 500 页上限，不能保证完整名单")
                        midpoint = (first + last) // 2
                        scan_window(scan_month, first, midpoint, profile)
                        scan_window(scan_month, midpoint + 1, last, profile)
                        return
                    if not raw:
                        break
                    pages_done += 1
                    examined += len(raw)
                    for movie in raw:
                        try:
                            movie_id = int(movie.get("id") or 0)
                            if not movie_id:
                                continue
                            votes = int(movie.get("vote_count") or 0)
                            score = float(movie.get("vote_average") or 0)
                            if profile == "mainstream" and votes < max(20, min_votes // 2):
                                continue
                            if profile != "mainstream" and (score < minimum or votes < min_votes):
                                continue
                            if movie_id in results:
                                if profile not in results[movie_id].setdefault("categories", []):
                                    results[movie_id]["categories"].append(profile)
                                continue
                            info = {key: movie.get(key) for key in (
                                "id", "title", "original_title", "release_date", "vote_average",
                                "vote_count", "original_language", "popularity", "overview",
                                "poster_path", "backdrop_path", "genre_ids")}
                            info["id"] = movie_id
                            info["title"] = info.get("title") or info.get("original_title") or str(movie_id)
                            info["media_type"] = "movie"
                            results[movie_id] = {
                                "tmdb_id": movie_id, "title": info.get("title") or str(movie_id),
                                "display_title": info.get("title") or str(movie_id),
                                "original_title": info.get("original_title") or "",
                                "year": year, "release_date": info["release_date"],
                                "score": float(movie.get("vote_average") or 0),
                                "vote_count": int(movie.get("vote_count") or 0),
                                "popularity": float(movie.get("popularity") or 0),
                                "categories": [profile],
                                "countries": [],
                                "poster_path": info.get("poster_path"), "localized": True,
                                "localization_version": 2,
                                "info": info,
                            }
                        except Exception as err:
                            raise RuntimeError(f"TMDB {movie.get('id')} 候选处理失败：{err}") from err
                    self._update_monthly_task(task_id, scan_progress=f"{scan_month} 月：已读 {pages_done} 页 / {examined} 部，符合评分 {len(results)} 部")
                    if page >= total_pages:
                        break
                    page += 1

            scan_months = range(1, 13) if month == 0 else (month,)
            for scan_month in scan_months:
                last_day = calendar.monthrange(year, scan_month)[1]
                scan_window(scan_month, 1, last_day, "high_quality")
                if month == 0:
                    scan_window(scan_month, 1, last_day, "mainstream")
            candidates = sorted(results.values(), key=lambda item: (
                -item["vote_count"], -item["popularity"], -item["score"],
                item["release_date"] or "", item["tmdb_id"]))
            scanned_at = datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds")
            scan_key = self._save_monthly_archive({**task, "scanned_at": scanned_at}, candidates, count_scan=True)
            self._update_monthly_task(
                task_id, candidates=candidates, scan_state="complete", scan_error="",
                scan_progress=f"已扫描 {pages_done} 页、{examined} 部；符合评分和人数规则 {len(candidates)} 部",
                scanned_at=scanned_at, scan_key=scan_key,
            )
            self._append_plugin_log("年度筛选" if month == 0 else "月份筛选", f"{year} 年{'全年' if month == 0 else str(month) + ' 月'}：{len(candidates)} 部符合；名单已保存")
        except Exception as err:
            self._update_monthly_task(task_id, scan_state="error", scan_error=str(err)[:300])
            self._append_plugin_log("月份筛选", f"{task_id} 扫描失败：{type(err).__name__}：{err}", "error")
        finally:
            self._monthly_scan_lock.release()

    def process_monthly_tasks(self) -> None:
        """旧版本年度自动扫描入口；升级后只允许首页控制已勾选的候选队列。"""
        return

    @staticmethod
    def _vote_count(media: MediaInfo) -> int:
        """MediaInfo 不暴露 vote_count 字段，从保留的 TMDB 原始数据中读取。"""
        info = getattr(media, "tmdb_info", None) or {}
        try:
            return int(info.get("vote_count") or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _popularity(media: MediaInfo) -> float:
        info = getattr(media, "tmdb_info", None) or {}
        try:
            return max(0.0, float(info.get("popularity") or 0))
        except (TypeError, ValueError):
            return 0.0

    def _rank_candidates(self, items: List[MediaInfo], recency_weight: float = 0.15,
                         scan_history: Optional[dict] = None) -> List[MediaInfo]:
        """先考虑口碑热度，再轻度倾向已上线一段时间且未反复搜空的电影。"""
        if not items:
            return []
        max_popularity = max((self._popularity(item) for item in items), default=1.0) or 1.0
        today = datetime.now().date()

        def score(media: MediaInfo) -> float:
            votes = self._vote_count(media)
            rating = float(getattr(media, "vote_average", 0) or 0)
            # 贝叶斯修正，避免极少投票的虚高评分霸榜。
            bayesian = (votes / (votes + 250.0)) * rating + (250.0 / (votes + 250.0)) * 6.5
            popularity = math.log1p(self._popularity(media)) / math.log1p(max_popularity)
            released = self._release_date(media)
            if released:
                age_days = max(0, (today - released).days)
                recency = max(0.0, 1.0 - age_days / 3650.0)
            else:
                recency = 0.0
                age_days = 3650
            availability = -0.12 if age_days < 14 else -0.04 if age_days < 45 else 0.04 if age_days < 365 else 0.0
            previous = (scan_history or {}).get(str(media.tmdb_id)) or {}
            if previous.get("status") == "no_resource":
                availability -= 0.06  # 旧的搜空记录过期后仍可重试，只是稍后搜索。
            return (bayesian / 10.0) * 0.55 + popularity * 0.25 + recency * recency_weight + availability + random.random() * 0.05

        return sorted(items, key=score, reverse=True)

    def _lottery_state(self) -> "candidate_pool.LotteryState":
        value = self.get_data(self._lottery_key)
        return candidate_pool.LotteryState.from_dict(value if isinstance(value, dict) else {})

    def _save_lottery_state(self, state: "candidate_pool.LotteryState") -> None:
        self.save_data(self._lottery_key, state.to_dict())

    def _discover_page(self, sort_by: str, vote_average: float, vote_count: int,
                       release_gte: str, release_lte: str, page: int) -> list:
        """直接调用 TMDB discover，支持同时指定上下界（官方推荐的年份切片做法）。

        注意：MoviePilot 的 ``tmdb.discover_movies`` 返回的是原始 dict 列表，
        不是 MediaInfo。必须显式转换，否则后续 getattr(media, "tmdb_id") 全部取到
        None，候选会被本地过滤器全部丢弃（表现为「原始 120 部，可用 0 部」）。
        """
        module = ModuleManager().get_running_module("TheMovieDbModule")
        tmdb = getattr(module, "tmdb", None)
        if not tmdb:
            raise RuntimeError("MoviePilot 的 TMDB 模块尚未就绪")
        params = {
            "sort_by": sort_by,
            "with_genres": "",
            "with_original_language": "",
            "with_keywords": "",
            "with_watch_providers": "",
            "vote_average.gte": max(0.0, float(vote_average)),
            "vote_count.gte": max(0, int(vote_count)),
            "release_date.gte": release_gte,
            "release_date.lte": release_lte,
            "page": max(1, min(int(page), candidate_pool.MAX_PAGE)),
        }
        raw = tmdb.discover_movies({k: v for k, v in params.items()
                                    if v not in ("", None)}) or []
        return [self._media_from_discover(row) for row in raw
                if isinstance(row, dict) and row.get("id")]

    @staticmethod
    def _media_from_discover(row: dict) -> MediaInfo:
        """把 TMDB discover 的原始 dict 转成 MediaInfo。"""
        release = str(row.get("release_date") or "")
        return MediaInfo(
            type=MediaType.MOVIE,
            tmdb_id=int(row["id"]),
            title=row.get("title") or row.get("original_title") or str(row["id"]),
            original_title=row.get("original_title") or "",
            year=release[:4],
            release_date=release or None,
            vote_average=float(row.get("vote_average") or 0) or None,
            vote_count=int(row.get("vote_count") or 0),
            popularity=float(row.get("popularity") or 0) or None,
            overview=row.get("overview") or "",
            poster_path=row.get("poster_path"),
            backdrop_path=row.get("backdrop_path"),
            original_language=row.get("original_language") or "",
            genre_ids=list(row.get("genre_ids") or []),
            tmdb_info=row,
        )

    def _all_library_random(self, today, scan_history: Optional[dict]) -> List[MediaInfo]:
        """按年份 + 排序分区轮转抽取，覆盖整个 TMDB 电影库。

        这是本次修复的核心：旧逻辑每轮只随机取 5 个页面，候选很快被推送去重记录吃光，
        表现为"随机任务在跑但几乎不查站点"。现在游标会持续向前推进，长期遍历全部年份分区。
        """
        state = self._lottery_state()
        now_year = today.year
        candidate_pool.ensure_partitions(
            state, self._all_library_start_year, now_year - 1)
        plan = candidate_pool.next_slice(state, batch=min(6, max(3, self._random_probe_limit // 10)))
        collected = []
        for year, sort_by, page in plan:
            try:
                collected.extend(self._discover_page(
                    sort_by=sort_by,
                    vote_average=max(5.5, self._min_score - 0.5),
                    vote_count=max(30, self._min_votes // 2),
                    release_gte=f"{year:04d}-01-01",
                    release_lte=f"{year:04d}-12-31",
                    page=page,
                ))
            except Exception as err:
                logger.warning(f"TMDB 全库随机读取失败：{year} {sort_by} p{page}：{err}")
        self._save_lottery_state(state)

        recent = list(state.recent or [])
        movies = candidate_pool.filter_and_shuffle(
            collected,
            min_score=self._min_score,
            min_votes=self._min_votes,
            now_year=now_year,
            recent_ids=recent,
        )
        if not movies:
            # 分区空时不封存游标：清空 recent 后允许回访，避免池子自我耗尽。
            state.recent = []
            self._save_lottery_state(state)
            movies = candidate_pool.filter_and_shuffle(
                collected,
                min_score=self._min_score,
                min_votes=self._min_votes,
                now_year=now_year,
                recent_ids=[],
            )
        state.recent = (recent + [int(m.tmdb_id) for m in movies
                                  if getattr(m, "tmdb_id", None)])[-500:]
        self._save_lottery_state(state)
        logger.info(
            f"随机池分区轮转：年份 {state.years[0] if state.years else '-'}-{state.years[-1] if state.years else '-'}，"
            f"本轮 {len(plan)} 页，原始 {len(collected)} 部，可用 {len(movies)} 部，已完成 {state.sweeps} 轮全库遍历")
        return movies

    def _candidate_buckets(self, scan_history: Optional[dict] = None, exclude_ids: Optional[set] = None) -> Dict[str, List[MediaInfo]]:
        today = datetime.now().date()
        local_buckets = self._candidate_buckets_from_catalog(today, scan_history=scan_history, exclude_ids=exclude_ids)
        if local_buckets is not None:
            return local_buckets
        self._append_plugin_log("豆瓣片库", "本地豆瓣电影片库为空，请先在「豆瓣电影片库」页点击一键同步豆瓣榜单/全分类片库", "warning")
        return {"new": [], "recent": [], "classic": [], "random": []}
        chain = TmdbChain()
        new_floor = today - timedelta(days=365)
        recent_floor = today - timedelta(days=365 * 5)
        cursor_value = self.get_data(self._candidate_cursor_key)
        try:
            cursor = int(cursor_value or 0)
        except (TypeError, ValueError):
            cursor = 0

        def discover(sort_by: str, score: float, votes: int, release: str, pages):
            result = []
            for page in pages:
                try:
                    result.extend(chain.tmdb_discover(
                        mtype=MediaType.MOVIE, sort_by=sort_by, with_genres="",
                        with_original_language="", with_keywords="", with_watch_providers="",
                        vote_average=score, vote_count=votes, release_date=release, page=page,
                    ) or [])
                except Exception as err:
                    logger.warning(f"TMDB 发现页读取失败：sort={sort_by}, page={page}, error={err}")
            return result

        # 每轮向后滚动热门页，同时为其他分组随机抽页；不再反复扫描固定前几页。
        rolling_pages = [((cursor + offset) % 20) + 1 for offset in range(5)]
        trending = []
        for page in rolling_pages:
            try:
                trending.extend(chain.tmdb_trending(page=page) or [])
            except Exception as err:
                logger.warning(f"TMDB 趋势页读取失败：page={page}, error={err}")
        new_source = trending + discover(
            "popularity.desc", max(5.5, self._min_score), 30, new_floor.isoformat(), rolling_pages
        )
        recent_source = discover(
            "popularity.desc", max(6.5, self._min_score), 200, recent_floor.isoformat(), random.sample(range(1, 41), 5)
        )
        classic_floor = f"{self._all_library_start_year:04d}-01-01"
        classic_source = discover(
            "vote_count.desc", max(7.0, self._min_score), 800, classic_floor, random.sample(range(1, 101), 6)
        )
        if self._all_library_enabled:
            random_movies = self._all_library_random(today, scan_history)
            random_source = []
        else:
            random_source = []
            for _ in range(5):
                floor_year = random.randint(self._all_library_start_year, max(self._all_library_start_year, today.year - 1))
                random_source.extend(discover(
                    random.choice(["popularity.desc", "vote_count.desc", "vote_average.desc"]),
                    self._min_score, self._min_votes, f"{floor_year}-01-01", [random.randint(1, 50)]
                ))
        self.save_data(self._candidate_cursor_key, (cursor + 5) % 20)

        excluded = {str(x) for x in (exclude_ids or set())}

        def unique(items, predicate):
            output, seen = [], set()
            for media in items:
                if media.type != MediaType.MOVIE or not media.tmdb_id:
                    continue
                tid = str(media.tmdb_id)
                if tid in excluded or media.tmdb_id in seen or not predicate(media):
                    continue
                seen.add(media.tmdb_id)
                output.append(media)
            return output

        new_pred = lambda m: bool(
            self._release_date(m) and new_floor <= self._release_date(m) <= today
            and float(getattr(m, "vote_average", 0) or 0) >= self._min_score)
        recent_pred = lambda m: bool(
            self._release_date(m) and recent_floor <= self._release_date(m) < new_floor
            and float(getattr(m, "vote_average", 0) or 0) >= max(6.5, self._min_score)
            and self._vote_count(m) >= 100)
        classic_pred = lambda m: bool(
            self._release_date(m) and self._release_date(m) < recent_floor
            and self._release_date(m).year >= self._all_library_start_year
            and float(getattr(m, "vote_average", 0) or 0) >= max(7.0, self._min_score)
            and self._vote_count(m) >= 500)

        new_movies = unique(new_source, new_pred)
        if len(new_movies) < 15:
            extra_pages = [((cursor + 5 + i) % 20) + 1 for i in range(3)]
            new_source.extend(discover("popularity.desc", max(5.5, self._min_score), 30, new_floor.isoformat(), extra_pages))
            new_movies = unique(new_source, new_pred)

        recent_movies = unique(recent_source, recent_pred)
        if len(recent_movies) < 15:
            recent_source.extend(discover("popularity.desc", max(6.5, self._min_score), 200, recent_floor.isoformat(), random.sample(range(1, 51), 3)))
            recent_movies = unique(recent_source, recent_pred)

        classic_movies = unique(classic_source, classic_pred)
        if len(classic_movies) < 15:
            classic_source.extend(discover("vote_count.desc", max(7.0, self._min_score), 800, classic_floor, random.sample(range(1, 151), 3)))
            classic_movies = unique(classic_source, classic_pred)
        if not self._all_library_enabled:
            random_movies = unique(random_source, lambda m: bool(
                self._release_date(m) and self._release_date(m) <= today
                and float(getattr(m, "vote_average", 0) or 0) >= self._min_score
                and self._vote_count(m) >= self._min_votes))
        return {
            "new": self._rank_candidates(new_movies, recency_weight=0.20, scan_history=scan_history),
            "recent": self._rank_candidates(recent_movies, recency_weight=0.15, scan_history=scan_history),
            "classic": self._rank_candidates(classic_movies, recency_weight=0.02, scan_history=scan_history),
            "random": self._rank_candidates(random_movies, recency_weight=0.08, scan_history=scan_history),
        }

    def _load_recent_pushes(self) -> Dict[str, str]:
        value = self.get_data(self._pushed_key)
        now = datetime.now()
        cutoff = now - timedelta(days=self._dedupe_days)
        if isinstance(value, list):
            return {str(item): now.isoformat(timespec="seconds") for item in value}
        if not isinstance(value, dict):
            return {}
        result = {}
        for tmdb_id, pushed_at in value.items():
            try:
                if datetime.fromisoformat(str(pushed_at)) >= cutoff:
                    result[str(tmdb_id)] = str(pushed_at)
            except (TypeError, ValueError):
                continue
        return result

    def _scan_scope(self) -> str:
        """站点或 MP 搜索过滤规则变化时，旧的无资源结论立即失效。"""
        rules = {}
        for key in (SystemConfigKey.SearchFilterRuleGroups,
                    SystemConfigKey.UserFilterRuleGroups,
                    SystemConfigKey.CustomFilterRules):
            try:
                rules[key.value] = self.systemconfig.get(key)
            except Exception:
                rules[key.value] = None
        payload = json.dumps({"sites": sorted(self._site_ids), "rules": rules,
                              "min_seeders": self._min_seeders},
                             ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]

    def _load_scan_cache(self, include_expired: bool = False) -> Dict[str, dict]:
        value = self.get_data(self._scan_cache_key)
        if not isinstance(value, dict):
            return {}
        now = datetime.now()
        result = {}
        scope = self._scan_scope()
        for tmdb_id, item in value.items():
            if not isinstance(item, dict):
                continue
            try:
                checked_at = datetime.fromisoformat(str(item.get("checked_at")))
            except (TypeError, ValueError):
                continue
            status = str(item.get("status"))
            if status in {"no_resource", "error"} and item.get("scope") != scope:
                continue
            try:
                age_days = int(item.get("age_days") if item.get("age_days") is not None else 3650)
            except (TypeError, ValueError):
                age_days = 3650
            ttl = (24 if status == "library" else
                   3 if status == "no_resource" and age_days < 30 else
                   6 if status == "no_resource" and age_days < 365 else
                   18 if status == "no_resource" else
                   0.25 if status == "error" else 0)
            if ((ttl and now - checked_at < timedelta(hours=ttl)) or
                    (include_expired and status == "no_resource" and
                     now - checked_at < timedelta(days=7))):
                result[str(tmdb_id)] = item
        return result

    @staticmethod
    def _torrent_identity(context: Context) -> str:
        torrent = context.torrent_info
        raw = f"{torrent.site}|{torrent.enclosure}|{torrent.page_url}|{torrent.title}"
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]

    def _already_in_library(self, media: MediaInfo) -> bool:
        meta = MetaInfo(title=media.title_year)
        exists, _ = DownloadChain().get_no_exists_info(meta=meta, mediainfo=media)
        return bool(exists)

    def _search_best(self, media: MediaInfo) -> Optional[Context]:
        """按 MoviePilot 搜索规则选择资源，失败分类由 _search_outcome 返回。"""
        outcome = self._search_outcome(int(media.tmdb_id))
        if outcome.contexts:
            return outcome.contexts[0]
        return None

    def _search_with_policy(self, media: MediaInfo, purpose: str = "random", bypass_subtitle: bool = False) -> "SearchOutcome":
        """带失败分类的搜索入口，供随机扫描与下载队列共用。"""
        return self._search_outcome(int(media.tmdb_id), purpose=purpose, bypass_subtitle=bypass_subtitle)

    def _load_pending(self) -> dict:
        value = self.get_data(self._pending_key)
        return value if isinstance(value, dict) else {}

    def _load_download_queue(self) -> List[dict]:
        value = self.get_data(self._download_queue_key)
        if not isinstance(value, list):
            return []
        for row in value:
            if isinstance(row, dict) and not row.get("created_at") and row.get("added_at"):
                row["created_at"] = row["added_at"]
        return value

    def _retire_exhausted_random_queue(self) -> int:
        """连续两次无匹配资源的随机片退出补位队列，移入随机无资源卡片列表。"""
        with self._queue_lock:
            queue = self._load_download_queue()
            exhausted = [item for item in queue if (
                item.get("source") != "annual"
                and int(item.get("resource_misses") or 0) >= 2
            )]
            retained = [item for item in queue if item not in exhausted]
            removed = len(exhausted)
            if removed:
                self.save_data(self._download_queue_key, retained)
                legacy = self._load_no_resource()
                existing_ids = {str(r.get("tmdb_id")) for r in legacy if isinstance(r, dict)}
                now_iso = datetime.now().isoformat(timespec="seconds")
                for item in exhausted:
                    tid = str(item.get("tmdb_id") or "")
                    if tid and tid not in existing_ids:
                        legacy.append({
                            "key": item.get("key") or f"tmdb:{tid}",
                            "tmdb_id": int(item["tmdb_id"]),
                            "kind": miss_policy.NO_RELEASE,
                            "checked_at": item.get("last_resource_check") or now_iso,
                            "last_resource_check": item.get("last_resource_check") or now_iso,
                            "scope": self._scan_scope(),
                            "age_days": 3650,
                            "misses": int(item.get("resource_misses") or 2),
                            "resource_misses": int(item.get("resource_misses") or 2),
                            "title": str(item.get("title") or ""),
                            "reason": str(item.get("last_error") or "所选站点中没有符合规则的资源"),
                            "source": item.get("source") or "random",
                        })
                        existing_ids.add(tid)
                self._save_no_resource(legacy)
                self._append_plugin_log(
                    "随机下载", f"{removed} 部连续两次无资源的电影已移入随机无资源列表")
            return removed

    def _load_no_resource(self) -> List[dict]:
        """返回「仍在冷却期内」的失败记录。

        旧版本随机任务会永久跳过这份名单，且不区分「站点没有种子」和「种子被过滤规则拒绝」。
        现在按失败类型给出冷却时间，过期自动放回候选池。
        """
        value = self.get_data(self._no_resource_key)
        if not isinstance(value, list):
            return []
        scope = self._scan_scope()
        alive = []
        for record in value:
            if not isinstance(record, dict):
                continue
            # 兼容 0.9.78 及更早的旧记录：没有 kind 的一律视为站点无资源，
            # checked_at 缺失时按已过期处理，让它们尽快重新进入随机池。
            if not record.get("kind"):
                record = dict(record)
                record["kind"] = miss_policy.NO_RELEASE
                try:
                    record["age_days"] = int(record.get("age_days") or 3650)
                except (TypeError, ValueError):
                    record["age_days"] = 3650
                record["checked_at"] = record.get("last_resource_check") or record.get("checked_at") or ""
            if miss_policy.is_blocked(record, scope):
                rec = dict(record)
                if not rec.get("key") and rec.get("tmdb_id"):
                    rec["key"] = f"tmdb:{rec['tmdb_id']}"
                if "resource_misses" not in rec:
                    rec["resource_misses"] = int(rec.get("misses") or 1)
                if not rec.get("last_resource_check"):
                    rec["last_resource_check"] = rec.get("checked_at") or ""
                age_val = int(rec.get("age_days") if rec.get("age_days") is not None else 3650)
                rec["is_new_movie"] = age_val < miss_policy.NEW_MOVIE_DAYS
                alive.append(rec)
        return alive

    def _save_no_resource(self, records: List[dict]) -> None:
        self.save_data(self._no_resource_key, (records or [])[-50000:])

    def _prune_ingested_no_resource(self, ingested_tmdb_ids: set) -> int:
        """自动从「新电影无资源 / 随机无资源」及失败记录中移除已经入库的影片。"""
        if not ingested_tmdb_ids:
            return 0
        id_set = {str(x) for x in ingested_tmdb_ids if str(x).strip()}
        if not id_set:
            return 0
        removed = 0
        with self._queue_lock:
            legacy = self.get_data(self._no_resource_key) or []
            if isinstance(legacy, list) and legacy:
                kept = [r for r in legacy if not (isinstance(r, dict) and str(r.get("tmdb_id") or "") in id_set)]
                if len(kept) < len(legacy):
                    removed = len(legacy) - len(kept)
                    self._save_no_resource(kept)
            misses = self.get_data(self._search_misses_key) or []
            if isinstance(misses, list) and misses:
                kept_m = [r for r in misses if not (isinstance(r, dict) and str(r.get("tmdb_id") or "") in id_set)]
                if len(kept_m) < len(misses):
                    removed = max(removed, len(misses) - len(kept_m))
                    self.save_data(self._search_misses_key, kept_m[-50000:])
        return removed

    @staticmethod
    def _format_release_age_cn(release_date_str: str, today_date=None) -> Tuple[int, str]:
        """将上映日期格式化为 (天数, 日月文案)，如 '15天'、'1个月20天'、'5个月1天'、'待上映(12天)'。"""
        raw = str(release_date_str or "").strip()[:10]
        if len(raw) < 10:
            return 99999, "未知"
        try:
            rd = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return 99999, "未知"
        today = today_date or datetime.now(tz=pytz.timezone(settings.TZ)).date()
        delta_days = (today - rd).days
        if delta_days < 0:
            return delta_days, f"待上映({abs(delta_days)}天)"
        if delta_days == 0:
            return 0, "今日上映"
        # 按自然月 + 天计算（如 1个月20天、5个月1天）
        months = (today.year - rd.year) * 12 + (today.month - rd.month)
        if today.day < rd.day:
            months -= 1
            prev_month_last_day = (today.replace(day=1) - timedelta(days=1)).day
            days = prev_month_last_day - rd.day + today.day
        else:
            days = today.day - rd.day
        if months <= 0:
            return delta_days, f"{delta_days}天"
        if days <= 0:
            return delta_days, f"{months}个月"
        return delta_days, f"{months}个月{days}天"

    _COUNTRY_LANG_HINTS = {
        "印度": ("hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "gu", "or", "as"),
        "伊朗": ("fa",),
        "泰国": ("th",),
        "土耳其": ("tr",),
        "俄罗斯": ("ru",),
        "日本": ("ja",),
        "韩国": ("ko",),
    }
    _COUNTRY_ISO_HINTS = {
        "印度": ("IN", "INDIA"),
        "伊朗": ("IR", "IRAN"),
        "泰国": ("TH", "THAILAND"),
        "土耳其": ("TR", "TURKEY"),
        "俄罗斯": ("RU", "RUSSIA"),
        "日本": ("JP", "JAPAN"),
        "韩国": ("KR", "KOREA"),
        "美国": ("US", "USA"),
        "英国": ("GB", "UK"),
        "法国": ("FR", "FRANCE"),
        "德国": ("DE", "GERMANY"),
    }

    def _is_excluded_country_movie(self, media: Any) -> str:
        """检查影片是否属于用户设置的排除国家/地区（仅作用于自动选片，不影响手动订阅/海报墙手动发送）。"""
        excl = [str(c).strip() for c in (self._excluded_countries or []) if str(c).strip()]
        if not excl:
            return ""
        # 1. 检查豆瓣片库国家字段（origin_country / countries / card_subtitle）
        raw_countries = ""
        for attr in ("origin_country", "countries", "country"):
            v = getattr(media, attr, None)
            if isinstance(v, (list, tuple, set)):
                raw_countries += " " + " ".join(str(x) for x in v)
            elif v:
                raw_countries += " " + str(v)
        # 尝试从本地豆瓣库补查 countries
        did = str(getattr(media, "douban_id", "") or "").strip()
        tid = getattr(media, "tmdb_id", None)
        if not raw_countries.strip() and (did or tid):
            try:
                db = self._get_catalog_db()
                row = db.get_movie_by_douban_id(did) if did else (db.get_movie_by_tmdb_id(int(tid)) if tid else None)
                if row:
                    raw_countries += " " + str(row.get("countries") or "")
            except Exception:
                pass
        # 检查 TMDB production_countries
        prod_countries = getattr(media, "production_countries", None) or []
        prod_tokens = set()
        for pc in prod_countries:
            if isinstance(pc, dict):
                if pc.get("iso_3166_1"):
                    prod_tokens.add(str(pc["iso_3166_1"]).upper())
                if pc.get("name"):
                    prod_tokens.add(str(pc["name"]).upper())
            elif pc:
                prod_tokens.add(str(pc).upper())
        orig_lang = str(getattr(media, "original_language", "") or "").strip().lower()

        for c in excl:
            if c in raw_countries:
                return c
            isos = self._COUNTRY_ISO_HINTS.get(c) or ()
            if any(iso in prod_tokens for iso in isos):
                return c
            langs = self._COUNTRY_LANG_HINTS.get(c) or ()
            if orig_lang and orig_lang in langs:
                return c
        return ""

    def _active_mp_subscribed_sets(self) -> Tuple[set, set, set]:
        """读取 MoviePilot 当前全部有效订阅，用于去重与展示「已订阅」状态（兼容 TMDB / 豆瓣 / 片名年份）。"""
        tmdb_ids, douban_ids, title_years = set(), set(), set()
        try:
            subs = SubscribeOper().list() or []
            for s in subs:
                raw_src = getattr(s, "media_source", "")
                src = str(getattr(raw_src, "value", raw_src) or "").strip().lower()
                mid = str(getattr(s, "media_id", "") or "").strip()
                if mid:
                    if "tmdb" in src or "themoviedb" in src:
                        tmdb_ids.add(mid)
                    elif src == "douban":
                        douban_ids.add(mid)
                nm = _normalize_douban_title(str(getattr(s, "name", "") or ""))
                yr = str(getattr(s, "year", "") or "")[:4]
                if nm and yr.isdigit():
                    title_years.add((nm, yr))
        except Exception as err:
            logger.debug(f"读取 MP 订阅列表跳过：{err}")
        if not tmdb_ids and not douban_ids and not title_years:
            try:
                import sqlite3
                db_path = Path(settings.CONFIG_PATH) / "user.db"
                if db_path.exists():
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
                    try:
                        cur = conn.execute("SELECT name, year, media_source, media_id FROM subscribe")
                        for name, year, raw_src, raw_mid in cur.fetchall():
                            s_src = str(raw_src or "").strip().lower()
                            mid = str(raw_mid or "").strip()
                            if mid:
                                if "tmdb" in s_src or "themoviedb" in s_src:
                                    tmdb_ids.add(mid)
                                elif s_src == "douban":
                                    douban_ids.add(mid)
                            nm = _normalize_douban_title(str(name or ""))
                            yr = str(year or "")[:4]
                            if nm and yr.isdigit():
                                title_years.add((nm, yr))
                    finally:
                        conn.close()
            except Exception as err:
                logger.debug(f"回退读取 user.db subscribe 表跳过：{err}")
        return tmdb_ids, douban_ids, title_years

    def _is_item_subscribed(self, item: dict, sub_tmdb: set, sub_douban: set, sub_ty: set) -> bool:
        tid = str(item.get("tmdb_id") or "").strip()
        if tid and tid in sub_tmdb:
            return True
        did = str(item.get("douban_id") or "").strip()
        if did and did in sub_douban:
            return True
        raw_title = str(item.get("title") or "")
        clean_title = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", raw_title).strip()
        nm = _normalize_douban_title(clean_title)
        yr = str(item.get("year") or item.get("release_date") or "")[:4]
        if not yr.isdigit():
            m = re.search(r"\(((?:19|20)\d{2})\)", raw_title)
            if m:
                yr = m.group(1)
        return bool(nm and yr.isdigit() and (nm, yr) in sub_ty)

    def _ensure_mp_movie_subscribe(
        self,
        tmdb_id: int,
        title: str,
        year: str = "",
        douban_id: str = "",
    ) -> Tuple[bool, str]:
        """为无资源新片创建 MoviePilot 原生电影订阅（已存在则自动跳过，绝不重复）。"""
        sub_tmdb, sub_douban, sub_ty = self._active_mp_subscribed_sets()
        clean_title = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", str(title or "")).strip()
        yr = str(year or "")[:4]
        if not yr.isdigit():
            m = re.search(r"\(((?:19|20)\d{2})\)", str(title or ""))
            yr = m.group(1) if m else ""
        probe = {"tmdb_id": tmdb_id, "douban_id": douban_id, "title": clean_title, "year": yr}
        if self._is_item_subscribed(probe, sub_tmdb, sub_douban, sub_ty):
            return False, "已在 MP 订阅中"
        try:
            sid, msg = SubscribeChain().add(
                title=clean_title or str(tmdb_id),
                year=yr,
                mtype=MediaType.MOVIE,
                media_source=MediaSource.TMDB,
                media_id=str(int(tmdb_id)),
                username="SmartMoviePush",
                message=False,
                exist_ok=True,
            )
            if sid:
                return True, f"已添加 MP 订阅 #{sid}"
            return False, str(msg or "未创建订阅")
        except Exception as err:
            logger.warning(f"自动转 MP 订阅失败（TMDB {tmdb_id} {clean_title}）：{err}")
            return False, f"订阅异常：{type(err).__name__}"

    def _api_subscribe_new_no_resource(self, payload: dict) -> dict:
        """异步后台将选中或全部未订阅的新电影无资源转入 MoviePilot 原生订阅（不阻塞界面，失败自动重试 1 次）。"""
        if not self._subscribe_job_lock.acquire(blocking=False):
            st = dict(self._subscribe_job_state)
            return {
                "success": False,
                "message": f"后台转 MP 订阅正在运行中（已处理 {st.get('done', 0)}/{st.get('total', 0)} 部），请稍候",
            }
        try:
            keys = payload.get("keys")
            selected = {str(k) for k in keys} if isinstance(keys, list) and keys else None
            items, _ = self._enrich_no_resource_items(self._load_no_resource(), fetch_tmdb=False)
            targets = []
            for it in items:
                if selected is not None:
                    if str(it.get("key") or "") in selected:
                        targets.append(dict(it))
                else:
                    if it.get("is_new_movie") and not it.get("subscribed"):
                        targets.append(dict(it))
            if not targets:
                self._subscribe_job_lock.release()
                return {"success": True, "message": "当前没有需要新增 MP 订阅的新片（可能均已订阅）"}
            self._subscribe_job_state = {
                "running": True,
                "total": len(targets),
                "done": 0,
                "added": 0,
                "existed": 0,
                "failed": 0,
                "message": f"后台正在转入 MP 订阅（0/{len(targets)} 部）…",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": "",
            }
            threading.Thread(
                target=self._subscribe_no_resource_worker,
                args=(targets,),
                daemon=True,
                name="SmartMoviePushSubscribeWorker",
            ).start()
            return {
                "success": True,
                "message": f"已启动后台转 MP 订阅（共 {len(targets)} 部），界面可正常操作",
            }
        except Exception:
            self._subscribe_job_lock.release()
            raise

    def _subscribe_no_resource_worker(self, targets: List[dict]) -> None:
        """后台逐部转 MP 订阅：每部失败自动重试第 2 次，仍失败则记录原因并继续下一部直到跑完。"""
        added, existed, failed = 0, 0, 0
        total = len(targets)
        fail_reasons: Dict[str, str] = {}
        ok_keys: set = set()
        try:
            for idx, it in enumerate(targets, 1):
                key = str(it.get("key") or "")
                title = str(it.get("title") or "")
                tid_raw = str(it.get("tmdb_id") or "").strip()
                yr = str(it.get("release_date") or it.get("year") or "")[:4]
                did = str(it.get("douban_id") or "")
                self._subscribe_job_state.update({
                    "done": idx - 1,
                    "added": added,
                    "existed": existed,
                    "failed": failed,
                    "message": f"正在转订阅 [{idx}/{total}]：{title}…",
                })
                if not tid_raw.isdigit():
                    failed += 1
                    fail_reasons[key] = "缺少 TMDB ID，找不到影片"
                    continue
                ok, msg = False, ""
                for attempt in range(2):
                    ok, msg = self._ensure_mp_movie_subscribe(
                        tmdb_id=int(tid_raw),
                        title=title,
                        year=yr,
                        douban_id=did,
                    )
                    if ok or "已在 MP 订阅" in msg or "已存在" in msg:
                        break
                    if attempt == 0:
                        self._subscribe_job_state["message"] = f"第 1 次失败，重试第 2 次 [{idx}/{total}]：{title}…"
                        time.sleep(1.5)
                if ok:
                    added += 1
                    ok_keys.add(key)
                elif "已在 MP 订阅" in msg or "已存在" in msg:
                    existed += 1
                    ok_keys.add(key)
                else:
                    failed += 1
                    short_err = str(msg or "找不到影片或识别失败").strip()[:40]
                    fail_reasons[key] = short_err
                    self._append_plugin_log("联动 MP 订阅", f"{title} 连续 2 次订阅失败，已跳过：{short_err}", "warning")

            # 将失败原因 / 清除已成功条目的旧错误写回 no_resource_movies
            with self._queue_lock:
                legacy = self.get_data(self._no_resource_key) or []
                if isinstance(legacy, list):
                    changed = False
                    for row in legacy:
                        if not isinstance(row, dict):
                            continue
                        rk = str(row.get("key") or "")
                        if rk in fail_reasons:
                            row["subscribe_error"] = fail_reasons[rk]
                            changed = True
                        elif rk in ok_keys and row.get("subscribe_error"):
                            row.pop("subscribe_error", None)
                            changed = True
                    if changed:
                        self._save_no_resource(legacy)

            summary_msg = f"后台转 MP 订阅完成：新增 {added} 部，已订阅跳过 {existed} 部" + (f"，失败 {failed} 部" if failed else "")
            self._subscribe_job_state.update({
                "running": False,
                "done": total,
                "added": added,
                "existed": existed,
                "failed": failed,
                "message": summary_msg,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            self._append_plugin_log("联动 MP 订阅", summary_msg)
        except Exception as err:
            logger.error(f"后台转 MP 订阅异常：{err}")
            self._subscribe_job_state.update({
                "running": False,
                "message": f"后台转订阅异常中断：{err}",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
        finally:
            self._subscribe_job_lock.release()

    def _enrich_no_resource_items(self, items: List[dict], fetch_tmdb: bool = False) -> Tuple[List[dict], bool]:
        """为无资源列表补全 TMDB 精确上映时间、已上映时长（月/天）与 MP 实时订阅状态。"""
        if not isinstance(items, list) or not items:
            return items or [], False
        today = datetime.now(tz=pytz.timezone(settings.TZ)).date()
        db = self._get_catalog_db()
        tmdb_api = TmdbApi() if fetch_tmdb else None
        sub_tmdb, sub_douban, sub_ty = self._active_mp_subscribed_sets()
        changed = False
        for item in items:
            if not isinstance(item, dict):
                continue
            rd = str(item.get("release_date") or "").strip()[:10]
            tid_raw = str(item.get("tmdb_id") or "").strip()
            # 豆瓣列表缺月日时曾写过 YYYY-01-01 占位符；也视为需向 TMDB 获取真实上映日期
            is_placeholder = len(rd) < 10 or rd.endswith("-01-01")
            if is_placeholder and tid_raw.isdigit():
                try:
                    row = db.get_movie_by_tmdb_id(int(tid_raw))
                    if row:
                        row_rd = str(row.get("release_date") or "").strip()[:10]
                        if len(row_rd) == 10 and not row_rd.endswith("-01-01"):
                            rd = row_rd
                            is_placeholder = False
                        if row.get("douban_id") and not item.get("douban_id"):
                            item["douban_id"] = str(row["douban_id"])
                            changed = True
                except Exception:
                    pass
            # 凌晨刷新或手动补全时，对缺失日期或未来待上映新片查 TMDB 更新最新档期
            need_tmdb_refresh = is_placeholder or (bool(item.get("is_new_movie")) and rd > today.isoformat())
            if need_tmdb_refresh and tmdb_api and tid_raw.isdigit():
                try:
                    info = tmdb_api.get_info(mtype=MediaType.MOVIE, tmdbid=int(tid_raw))
                    if isinstance(info, dict):
                        tmdb_rd = str(info.get("release_date") or "").strip()[:10]
                        if len(tmdb_rd) == 10:
                            rd = tmdb_rd
                            is_placeholder = False
                            if item.get("douban_id"):
                                db.update_tmdb_mapping(
                                    douban_id=str(item["douban_id"]),
                                    tmdb_id=int(tid_raw),
                                    release_date=tmdb_rd,
                                )
                except Exception:
                    pass
            if len(rd) == 10 and not rd.endswith("-01-01"):
                if item.get("release_date") != rd:
                    item["release_date"] = rd
                    changed = True
                age_days, age_text = self._format_release_age_cn(rd, today_date=today)
            else:
                age_days, age_text = 99999, "未知"
            if item.get("release_age_text") != age_text:
                item["release_age_text"] = age_text
                changed = True
            if age_days != 99999:
                new_flag = age_days <= 180
                if item.get("age_days") != age_days or item.get("is_new_movie") != new_flag:
                    item["age_days"] = age_days
                    item["is_new_movie"] = new_flag
                    changed = True
            item["subscribed"] = self._is_item_subscribed(item, sub_tmdb, sub_douban, sub_ty)
        return items, changed

    def _refresh_no_resource_release_ages(self, fetch_tmdb: bool = True) -> int:
        """每日 00:00 刷新无资源列表的上映时长，并将满 6 个月的新片自动移入老电影无资源。"""
        with self._queue_lock:
            legacy = self.get_data(self._no_resource_key) or []
            if not isinstance(legacy, list) or not legacy:
                return 0
            updated, changed = self._enrich_no_resource_items(legacy, fetch_tmdb=fetch_tmdb)
            if changed:
                self._save_no_resource(updated)
            return len(updated)

    def _record_search_miss(self, media: MediaInfo, source: str, kind: str,
                            detail: str = "", add_to_no_resource_card: bool = True,
                            item_key: str = "") -> dict:
        """把一次搜索失败写入冷却表（按 TMDB ID 去重更新）。"""
        with self._queue_lock:
            existing_misses = [item for item in (self.get_data(self._search_misses_key) or [])
                               if isinstance(item, dict)]
            previous = next((item for item in existing_misses
                             if str(item.get("tmdb_id")) == str(media.tmdb_id)), None)
            records = [item for item in existing_misses
                       if str(item.get("tmdb_id")) != str(media.tmdb_id)]
            misses = int((previous or {}).get("misses") or 0) + 1
            released = self._release_date(media)
            age_days = max(0, (datetime.now().date() - released).days) if released else 3650
            checked_at = datetime.now().isoformat(timespec="seconds")
            record = miss_policy.MissRecord(
                tmdb_id=int(media.tmdb_id),
                kind=kind,
                checked_at=checked_at,
                scope=self._scan_scope(),
                age_days=age_days,
                misses=misses,
                title=str(media.title_year or media.title or ""),
                reason=detail[:300],
                source=source,
            ).to_dict()
            record["key"] = item_key or f"tmdb:{int(media.tmdb_id)}"
            record["resource_misses"] = misses
            record["last_resource_check"] = checked_at
            record["is_new_movie"] = age_days < miss_policy.NEW_MOVIE_DAYS
            record["permanent"] = kind in (miss_policy.NO_RELEASE, miss_policy.FILTERED)
            records.append(record)
            self.save_data(self._search_misses_key, records[-50000:])
        # 写入无资源卡片列表（按上映 6 个月自动区分新电影无资源 / 老电影无资源）
        if add_to_no_resource_card and kind in (miss_policy.NO_RELEASE, miss_policy.FILTERED):
            with self._queue_lock:
                legacy = [item for item in self._load_no_resource()
                          if str(item.get("tmdb_id")) != str(media.tmdb_id)]
                legacy.append(record)
                self._save_no_resource(legacy)
        _is_new_movie = bool(record.get("is_new_movie"))
        _tmdb_id_str = str(getattr(media, "tmdb_id", "") or "").strip()
        if self._auto_subscribe_new_no_resource and _is_new_movie and _tmdb_id_str.isdigit():
            try:
                ok_sub, sub_msg = self._ensure_mp_movie_subscribe(
                    tmdb_id=int(_tmdb_id_str),
                    title=str(media.title or media.title_year or ""),
                    year=str(getattr(media, "release_date", "") or getattr(media, "year", "") or "")[:4],
                    douban_id=str(getattr(media, "douban_id", "") or ""),
                )
                if ok_sub:
                    self._append_plugin_log("联动 MP 订阅", f"{media.title_year}（新片暂无资源）→ {sub_msg}")
            except Exception as err:
                logger.debug(f"新片无资源自动转订阅跳过：{err}")
        return record

    def _clear_search_miss(self, tmdb_id: Any) -> None:
        movie_id = str(tmdb_id or "")
        if not movie_id:
            return
        with self._queue_lock:
            misses = [item for item in (self.get_data(self._search_misses_key) or [])
                      if isinstance(item, dict) and str(item.get("tmdb_id")) != movie_id]
            self.save_data(self._search_misses_key, misses)
            legacy = [item for item in (self.get_data(self._no_resource_key) or [])
                      if isinstance(item, dict) and str(item.get("tmdb_id")) != movie_id]
            self._save_no_resource(legacy)

    def _remove_queued_movie(self, tmdb_id: Any, reason: str = "已提交下载") -> int:
        """同片已提交或由其他来源处理后清除等候项；调用者须持有 _queue_lock。"""
        movie_id = str(tmdb_id or "")
        if not movie_id:
            return 0
        queue = self._load_download_queue()
        retained = [item for item in queue if str(item.get("tmdb_id") or "") != movie_id]
        removed = len(queue) - len(retained)
        if removed:
            self.save_data(self._download_queue_key, retained)
            self._append_plugin_log("队列去重", f"TMDB {movie_id} {reason}，移除 {removed} 条同片等候任务")
        return removed

    def _load_download_history(self) -> List[dict]:
        value = self.get_data(self._download_history_key)
        return value if isinstance(value, list) else []

    def _history_archive(self):
        connection = sqlite3.connect(str(self.get_data_path() / "download_history.sqlite"), timeout=20)
        connection.execute("CREATE TABLE IF NOT EXISTS history_archive (uid TEXT PRIMARY KEY, submitted_at TEXT, payload TEXT NOT NULL)")
        return connection

    def _save_download_history(self, history: List[dict]) -> None:
        """热数据仍保持 1000 条；淘汰的历史安全归档，供月/年统计使用。"""
        for item in history:
            if not item.get("record_uid"):
                identity = [item.get("submitted_at"), item.get("download_id"),
                            item.get("tmdb_id"), item.get("title")]
                item["record_uid"] = hashlib.sha256(
                    json.dumps(identity, ensure_ascii=False).encode("utf-8")
                ).hexdigest()
        older = history[:-1000]
        if older:
            try:
                with self._history_archive_lock:
                    with closing(self._history_archive()) as db:
                        with db:
                            db.executemany(
                                "INSERT OR REPLACE INTO history_archive(uid, submitted_at, payload) VALUES (?, ?, ?)",
                                [(item["record_uid"], str(item.get("submitted_at") or ""),
                                  json.dumps(item, ensure_ascii=False)) for item in older],
                            )
            except Exception as err:
                # 归档失败时宁可暂时放大 MP 记录，也不丢失淘汰的任务。
                self._report_error("历史归档", f"归档本插件历史下载记录失败，暂不截断：{err}")
                self.save_data(self._download_history_key, history)
                return
        self.save_data(self._download_history_key, history[-1000:])

    def _load_stats_history(self) -> List[dict]:
        active = self._load_download_history()
        try:
            with self._history_archive_lock:
                with closing(self._history_archive()) as db:
                    older = [json.loads(row[0]) for row in db.execute("SELECT payload FROM history_archive")]
            active_ids = {str(item.get("record_uid")) for item in active if item.get("record_uid")}
            return [item for item in older if str(item.get("record_uid")) not in active_ids] + active
        except Exception as err:
            self._report_error("历史归档", f"读取本插件历史归档失败，统计仅含近期记录：{err}")
            return active

    def _save_reconciled_history(self, changed_items: List[dict]) -> None:
        """把后续核验结果写回原记录，归档后仍保留原提交日期。"""
        if not changed_items:
            return
        changes = {str(item.get("record_uid")): item for item in changed_items
                   if item.get("record_uid")}
        if not changes:
            self._report_error("历史核验", "核验记录缺少 record_uid，无法安全写回历史")
            return
        active = self._load_download_history()
        active_ids = {str(item.get("record_uid")) for item in active if item.get("record_uid")}
        active_changed = False
        for index, item in enumerate(active):
            updated = changes.get(str(item.get("record_uid")))
            if updated is not None:
                active[index] = updated
                active_changed = True
        if active_changed:
            self._save_download_history(active)
        archived = [item for uid, item in changes.items() if uid not in active_ids]
        if archived:
            try:
                with self._history_archive_lock:
                    with closing(self._history_archive()) as db:
                        with db:
                            db.executemany(
                                "UPDATE history_archive SET payload = ? WHERE uid = ?",
                                [(json.dumps(item, ensure_ascii=False), item["record_uid"])
                                 for item in archived],
                            )
            except Exception as err:
                self._report_error("历史归档", f"写回归档下载状态失败：{err}")

    def _history_total_count(self, active: Optional[List[dict]] = None) -> int:
        active = active if active is not None else self._load_download_history()
        try:
            with self._history_archive_lock:
                with closing(self._history_archive()) as db:
                    archived = int(db.execute("SELECT COUNT(*) FROM history_archive").fetchone()[0])
            return len(active) + archived
        except Exception as err:
            self._report_error("历史归档", f"读取本插件历史总数失败：{err}")
            return len(active)

    def _migrate_legacy_organized_history(self) -> None:
        """迁移旧记录：MP 整理能证明下载完成，但不能证明 Emby 入库。"""
        history = self._load_download_history()
        changed = 0
        for item in history:
            legacy = item.pop("completed_at", None)
            if legacy:
                item.setdefault("organized_at", legacy)
                if not item.get("emby_ingested_at"):
                    item["status"] = "organized"
                changed += 1
            if item.get("organized_at") and not item.get("download_completed_at"):
                item["download_completed_at"] = item["organized_at"]
                item["download_completion_source"] = "transfer"
                changed += 1
        if changed:
            self._save_download_history(history)
            self._append_plugin_log("入库核验", f"已将 {changed} 条旧整理记录改为等待 Emby 核验")

    def _load_plugin_logs(self) -> List[dict]:
        value = self.get_data(self._plugin_logs_key)
        return value if isinstance(value, list) else []

    def _append_plugin_log(self, category: str, message: str, level: str = "info",
                           notify: bool = True) -> None:
        message = self._safe_error_text(message) if level == "error" else str(message or "")
        with self._plugin_log_lock:
            logs = self._load_plugin_logs()
            logs.append({
                "created_at": datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
                "category": str(category or "运行"),
                "message": message,
                "level": str(level or "info"),
            })
            self.save_data(self._plugin_logs_key, logs[-1000:])
        if level == "error" and notify:
            self._notify_plugin_error(str(category or "运行"), message)

    @staticmethod
    def _safe_error_text(message: Any) -> str:
        """Exception messages can contain service URLs with credentials."""
        text = str(message or "")
        text = re.sub(r"(?i)([?&](?:api[_-]?key|token|password|passwd|secret|auth|authorization)=)[^\s&#]+",
                      r"\1[REDACTED]", text)
        text = re.sub(r"(?i)(\b(?:api[_-]?key|token|password|passwd|secret|authorization)\s*[:=]\s*)[^\s,;]+",
                      r"\1[REDACTED]", text)
        text = re.sub(r"(/bot)\d+:[A-Za-z0-9_-]+", r"\1[REDACTED]", text)
        return text[:1200]

    def _notify_plugin_error(self, category: str, message: str) -> None:
        """Send one TG alert per distinct error in 30 minutes; keep every occurrence in plugin logs."""
        signature = hashlib.sha256(f"{category}\n{message}".encode("utf-8")).hexdigest()
        now = time.time()
        try:
            with self._error_alert_lock:
                alerts = self.get_data(self._error_alerts_key)
                alerts = alerts if isinstance(alerts, dict) else {}
                previous = alerts.get(signature)
                if isinstance(previous, (int, float)) and now - previous < 1800:
                    return
                alerts = {key: stamp for key, stamp in alerts.items()
                          if isinstance(stamp, (int, float)) and now - stamp < 1800}
                alerts[signature] = now
                self.save_data(self._error_alerts_key, alerts)
        except Exception as err:
            logger.warning(f"保存智能下载插件错误告警限频状态失败：{type(err).__name__}")

        def send_alert() -> None:
            try:
                _, result = self._send_telegram_direct(
                    title="⚠️ 智能下载插件错误",
                    text=(f"时间：{datetime.now(tz=pytz.timezone(settings.TZ)):%Y-%m-%d %H:%M}\n"
                          f"位置：{category}\n原因：{message}"),
                    userid=self._telegram_target(),
                )
                if not result:
                    logger.warning("智能下载插件错误告警未送达 Telegram；错误已保留在插件日志")
            except Exception as err:
                logger.warning(f"智能下载插件错误告警发送失败：{type(err).__name__}")

        threading.Thread(target=send_alert, daemon=True, name="smartmoviepush-error-alert").start()

    def _report_error(self, category: str, message: str, exc_info: bool = False,
                      notify: bool = True) -> None:
        logger.error(self._safe_error_text(message), exc_info=exc_info)
        try:
            self._append_plugin_log(category, message, "error", notify=notify)
        except Exception as err:
            logger.warning(f"智能下载插件错误未能写入插件日志：{type(err).__name__}")

    def _set_run_status(self, run_id: str, source: str, stage: str,
                        detail: str = "", **counts: Any) -> None:
        status = {
            "run_id": run_id, "source": source, "stage": stage,
            "detail": detail,
            "updated_at": datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
        }
        status.update(counts)
        self.save_data(self._run_status_key, status)

    @staticmethod
    def _format_result_time(value: str) -> str:
        try:
            when = datetime.fromisoformat(str(value))
            when = when.astimezone(pytz.timezone(settings.TZ))
            return f"{when.year}.{when.month}.{when.day} {when.hour:02d}:{when.minute:02d}"
        except (TypeError, ValueError):
            return ""

    def _display_run_status(self, value: Any) -> dict:
        status = dict(value) if isinstance(value, dict) else {}
        shown_at = self._format_result_time(status.get("updated_at"))
        if not shown_at:
            return status
        detail = str(status.get("detail") or "")
        if status.get("target"):
            detail += (f"（目标 {status['target']}，已查询 {status.get('searched') or 0}，"
                       f"选中 {status.get('selected') or 0}，已推送 {status.get('sent') or 0}）")
            status.pop("target", None)
        status["detail"] = f"{detail} · {shown_at}"
        # 旧版前端也会单独追加 updated_at；展示数据中移除它，避免时间重复。
        status.pop("updated_at", None)
        status["time_in_detail"] = True
        return status

    @staticmethod
    def _download_history_identity(item: dict) -> str:
        tmdb_id = item.get("tmdb_id")
        if tmdb_id not in (None, ""):
            return f"tmdb:{tmdb_id}"
        title = " ".join(str(item.get("title") or "").lower().split())
        return f"title:{title}"

    def _backfill_download_history(self, force: bool = False) -> dict:
        """从 MoviePilot 下载历史补回本插件旧版本提交的电影。"""
        if not force and self.get_data(self._history_backfill_key):
            return {"success": True, "added": 0, "total": len(self._load_download_history())}

        try:
            records = []
            oper = DownloadHistoryOper()
            # 下载历史按新到旧分页；设置安全上限，避免异常数据库无限扫描。
            for page in range(1, 101):
                batch = oper.list_by_page(page=page, count=200) or []
                if not batch:
                    break
                for item in batch:
                    note = getattr(item, "note", None)
                    # 只认 download_single() 写入数据库的插件专属来源；
                    # username 可能由界面或调用方传入，不能用于判断归属。
                    if isinstance(note, dict) and note.get("source") == self.__class__.__name__:
                        records.append(item)
                if len(batch) < 200:
                    break

            # 丢弃上一版按 username 补录的项目，再按专属 source 重新构建。
            # 插件运行期间直接记录的项目没有 backfilled 标记，会被保留。
            history = [item for item in self._load_download_history() if not item.get("backfilled")]
            identities = {self._download_history_identity(item) for item in history}
            added = 0
            # 数据库返回新到旧，倒序写入可保持页面上的时间顺序。
            for record in reversed(records):
                title = str(getattr(record, "title", "") or "").strip()
                year = str(getattr(record, "year", "") or "").strip()
                display_title = title
                if year and year not in title:
                    display_title = f"{title} ({year})"
                item = {
                    "tmdb_id": getattr(record, "tmdbid", None),
                    "title": display_title or f"TMDB {getattr(record, 'tmdbid', '')}",
                    "media_title": title,
                    "year": year,
                    "download_id": str(getattr(record, "download_hash", "") or ""),
                    "submitted_at": str(getattr(record, "date", "") or ""),
                    "backfilled": True,
                }
                identity = self._download_history_identity(item)
                if identity in identities:
                    continue
                identities.add(identity)
                history.append(item)
                added += 1

            history.sort(key=lambda item: str(item.get("submitted_at") or ""))
            self._save_download_history(history)
            self.save_data(self._history_backfill_key, {
                "completed_at": datetime.now().isoformat(timespec="seconds"),
                "matched": len(records),
            })
            logger.info(f"智能电影推荐历史补录完成：匹配 {len(records)} 条，新增 {added} 条")
            return {"success": True, "added": added, "total": len(history[-1000:])}
        except Exception as err:
            self._report_error("历史补录", f"智能电影推荐历史补录失败：{err}")
            return {"success": False, "added": 0, "total": len(self._load_download_history()), "error": str(err)}

    def _active_download_count(self) -> int:
        """MoviePilot 仅返回带其内置标签且处于下载中的任务。"""
        try:
            return len(DownloadChain().downloading() or [])
        except Exception as err:
            # 读取失败时按已满处理，避免失联期间无限向下载器提交。
            self._report_error("下载核验", f"读取 MoviePilot 正在下载任务失败：{err}")
            return self._max_active_downloads

    def _active_download_breakdown(self, torrents: Optional[List[Any]] = None,
                                   history: Optional[List[dict]] = None) -> Dict[str, int]:
        """精确拆分本插件年度、随机电影和其他来源的活动任务。"""
        try:
            if torrents is None:
                torrents = DownloadChain().downloading() or []
            if history is None:
                history = self._load_stats_history()
            known_hashes = {str(item.get("download_id") or "").strip().lower()
                            for item in history if item.get("download_id")}
            annual_hashes = {str(item.get("download_id") or "").strip().lower()
                             for item in history if item.get("source") == "annual" and item.get("download_id")}
            annual_ids = {str(item.get("tmdb_id")) for item in history
                          if item.get("source") == "annual" and item.get("tmdb_id")}
            annual = random_movies = external = 0
            for row in torrents:
                row_hash = str(self._download_value(
                    row, "download_hash", "hash", "torrent_hash", "infohash", "info_hash"
                ) or "").strip().lower()
                tags = self._download_value(row, "tags", "tag", "labels", "label") or ""
                if isinstance(tags, (list, tuple, set)):
                    tags = ",".join(str(value) for value in tags)
                source = str(self._download_value(row, "source", "plugin") or "")
                plugin_owned = ("智能下载电影" in str(tags)
                                or source == self.__class__.__name__
                                or bool(row_hash and row_hash in known_hashes))
                row_ids = self._mp_active_movie_ids([row])
                if plugin_owned and (row_hash in annual_hashes or bool(row_ids & annual_ids)):
                    annual += 1
                elif plugin_owned:
                    random_movies += 1
                else:
                    external += 1
            return {
                "annual": annual,
                "random": random_movies,
                "external": external,
                "total": len(torrents),
            }
        except Exception as err:
            self._report_error("下载核验", f"无法区分年度与随机下载任务，暂停新增：{err}")
            return {
                "annual": self._annual_max_active_downloads,
                "random": self._max_active_downloads,
                "external": 0,
                "total": self._annual_max_active_downloads + self._max_active_downloads,
            }

    def _active_download_counts(self, torrents: Optional[List[Any]] = None,
                                history: Optional[List[dict]] = None) -> Tuple[int, int]:
        """兼容旧调用：只返回本插件年度与随机电影占用，不让外部任务挤占槽位。"""
        breakdown = self._active_download_breakdown(torrents=torrents, history=history)
        return breakdown["annual"], breakdown["random"]

    @staticmethod
    def _mp_active_movie_ids(torrents: List[Any]) -> set:
        """仅用 MP 下载历史附带的 TMDB ID 去重，不按片名猜测。"""
        movie_ids = set()
        for torrent in torrents:
            media = getattr(torrent, "media", None)
            if isinstance(torrent, dict):
                media = torrent.get("media") or media
            if isinstance(media, dict):
                raw_id = media.get("tmdbid") or media.get("tmdb_id")
            else:
                raw_id = getattr(media, "tmdbid", None) or getattr(media, "tmdb_id", None)
            if raw_id:
                movie_ids.add(str(raw_id))
        return movie_ids

    @staticmethod
    def _download_value(item: Any, *keys: str) -> Any:
        data = item if isinstance(item, dict) else None
        for key in keys:
            if data is not None and data.get(key) is not None:
                return data.get(key)
            value = getattr(item, key, None)
            if value is not None:
                return value
        return None

    @staticmethod
    def _format_speed(value: Any) -> str:
        if value in (None, ""):
            return "-"
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return "-"
            if "/s" in raw.lower():
                return raw
            m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)(?:i?B)?$", raw, re.IGNORECASE)
            if m:
                num, prefix = m.group(1), m.group(2).upper()
                unit = f"{prefix}B/s" if prefix else "B/s"
                return f"{num} {unit}"
            return raw
        try:
            speed = float(value)
            units = ["B/s", "KB/s", "MB/s", "GB/s"]
            index = 0
            while speed >= 1024 and index < len(units) - 1:
                speed /= 1024
                index += 1
            return f"{speed:.1f} {units[index]}"
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _localized_download_state(value: Any, progress: float = 0) -> str:
        state = str(value or "").strip().lower()
        names = {
            "downloading": "下载中", "forceddl": "强制下载中", "metadl": "获取种子信息",
            "stalleddl": "等待下载", "queueddl": "排队下载", "checkingdl": "检查文件中",
            "pauseddl": "已暂停", "stoppeddl": "已停止", "allocating": "分配空间中",
            "moving": "移动文件中", "checkingresume": "检查恢复数据",
            "uploading": "做种中", "forcedup": "强制做种中", "stalledup": "等待做种",
            "queuedup": "排队做种", "pausedup": "已暂停做种", "stoppedup": "已停止做种",
            "error": "下载错误", "missingfiles": "文件缺失", "unknown": "状态未知",
        }
        if state in names:
            return names[state]
        if re.search(r"[\u4e00-\u9fff]", str(value or "")):
            return str(value)
        return "已完成" if progress >= 100 else "状态未知"

    def _is_plugin_download_row(self, row: Any, history: List[dict]) -> bool:
        known_hashes = {
            str(item.get("download_id") or "").strip().lower()
            for item in history if item.get("download_id")
        }
        row_hash = str(self._download_value(
            row, "download_hash", "hash", "torrent_hash", "infohash", "info_hash"
        ) or "").strip().lower()
        tags = self._download_value(row, "tags", "tag", "labels", "label") or ""
        if isinstance(tags, (list, tuple, set)):
            tags = ",".join(str(value) for value in tags)
        if "智能下载电影" in str(tags):
            return True
        if row_hash:
            return row_hash in known_hashes
        # 不使用片名/TMDB 模糊匹配，避免把用户手动下载的同名影片算成本插件任务。
        return str(self._download_value(row, "source", "plugin") or "") == self.__class__.__name__

    def _archived_chinese_movie_title(self, tmdb_id: Any, fallback_year: Any = None) -> str:
        """旧下载记录没有中文名时，从已保存的年度片单恢复译名，不访问 TMDB。"""
        if not tmdb_id:
            return ""
        path = self.get_data_path() / "monthly_scans.sqlite"
        if not path.is_file():
            return ""
        try:
            with closing(sqlite3.connect(str(path), timeout=1)) as db:
                row = db.execute("SELECT payload FROM monthly_scan_movies WHERE tmdb_id=? LIMIT 1",
                                 (str(tmdb_id),)).fetchone()
            movie = json.loads(row[0]) if row else {}
            title = str(movie.get("display_title") or movie.get("title") or "").strip()
            if not re.search(r"[\u4e00-\u9fff]", title):
                return ""
            year = str(fallback_year or movie.get("year") or str(movie.get("release_date") or "")[:4]).strip()
            return f"{title} ({year})" if year and not title.endswith(f"({year})") else title
        except (OSError, sqlite3.Error, ValueError, TypeError) as err:
            logger.debug(f"年度片单中文名称读取失败：{type(err).__name__}")
            return ""

    def _active_download_snapshot(self) -> Tuple[int, List[dict]]:
        """仅返回由本插件提交、当前仍在下载的任务实时摘要。"""
        try:
            downloads = DownloadChain().downloading() or []
            history = self._load_download_history()
            records = {str(item.get("download_id") or "").strip().lower(): item
                       for item in history if item.get("download_id")}
            items = []
            for row in downloads:
                if not self._is_plugin_download_row(row, history):
                    continue
                row_hash = str(self._download_value(
                    row, "download_hash", "hash", "torrent_hash", "infohash", "info_hash"
                ) or "").strip().lower()
                record = records.get(row_hash) or {}
                raw_title = str(self._download_value(row, "title", "name", "torrent_name") or "").strip()
                media = self._download_value(row, "media", "media_info")
                media_title = str(self._download_value(media, "title", "title_year") or "").strip() if media else ""
                saved_title = str(record.get("title") or "").strip()
                title = next((candidate for candidate in (saved_title, media_title, raw_title)
                              if re.search(r"[\u4e00-\u9fff]", candidate)),
                             saved_title or media_title or raw_title or "未命名任务")
                if not re.search(r"[\u4e00-\u9fff]", title):
                    title = self._archived_chinese_movie_title(
                        record.get("tmdb_id") or self._download_value(media, "tmdbid", "tmdb_id"),
                        record.get("year")) or title
                progress = self._download_value(row, "progress", "percent", "completion") or 0
                try:
                    progress = round(float(progress), 1)
                except (TypeError, ValueError):
                    progress = 0
                if 0 < progress <= 1:
                    progress = round(progress * 100, 1)
                speed = self._download_value(
                    row, "dlspeed", "download_speed", "downloadSpeed", "speed"
                )
                items.append({
                    "title": str(title),
                    "source": record.get("source") or "legacy",
                    "progress": min(max(progress, 0), 100),
                    "speed": self._format_speed(speed),
                    "state": self._localized_download_state(
                        self._download_value(row, "state", "status"), progress),
                    "eta": str(self._download_value(row, "eta", "remaining_time") or "-"),
                })
            return len(items), items
        except Exception as err:
            self._report_error("下载核验", f"读取 MoviePilot 正在下载详情失败：{err}")
            return 0, []

    @staticmethod
    def _serialize_context_for_queue(media: Any, context: Any) -> Optional[dict]:
        """将已命中的种子与媒体信息持久化为 JSON 快照，随等候队列落盘，重启 MP 不丢失，补位时 0 搜索直提。"""
        try:
            torrent = getattr(context, "torrent_info", None)
            if not torrent or not getattr(torrent, "enclosure", None):
                return None
            t_fields = (
                "site", "site_name", "site_cookie", "site_ua", "site_proxy", "site_order",
                "site_downloader", "title", "description", "imdbid", "enclosure", "page_url",
                "size", "seeders", "peers", "grabs", "pubdate", "date_elapsed", "freedate",
                "uploadvolumefactor", "downloadvolumefactor", "hit_and_run", "labels",
                "pri_order", "volume_factor",
            )
            t_dict = {}
            for k in t_fields:
                v = getattr(torrent, k, None)
                if v is not None:
                    t_dict[k] = v if isinstance(v, (str, int, float, bool, list)) else str(v)
            m_src = getattr(context, "media_info", None) or media
            m_dict = {}
            if m_src is not None:
                for k in ("tmdb_id", "imdb_id", "douban_id", "title", "en_title", "original_title",
                          "year", "release_date", "category", "poster_path", "backdrop_path",
                          "overview", "original_language"):
                    v = getattr(m_src, k, None)
                    if v is not None:
                        m_dict[k] = v if isinstance(v, (str, int, float, bool)) else str(v)
            return {"cached_at": time.time(), "torrent": t_dict, "media": m_dict}
        except Exception:
            return None

    @staticmethod
    def _restore_context_from_queue(item: dict, max_age_seconds: int = 172800) -> Optional[Context]:
        """从队列持久化快照还原 Context（48 小时内有效）；供补位 0 搜索直接提交下载。"""
        try:
            payload = item.get("cached_context")
            if not isinstance(payload, dict):
                return None
            cached_at = float(payload.get("cached_at") or 0)
            if cached_at <= 0 or (time.time() - cached_at) > max_age_seconds:
                return None
            t_dict = payload.get("torrent") or {}
            m_dict = payload.get("media") or {}
            if not t_dict.get("enclosure"):
                return None
            torrent = TorrentInfo()
            for k, v in t_dict.items():
                try:
                    setattr(torrent, k, v)
                except Exception:
                    pass
            media = MediaInfo()
            media.type = MediaType.MOVIE
            for k, v in m_dict.items():
                try:
                    setattr(media, k, v)
                except Exception:
                    pass
            if not getattr(media, "tmdb_id", None) and item.get("tmdb_id"):
                media.tmdb_id = int(item["tmdb_id"])
            if not getattr(media, "title", None) and item.get("title"):
                media.title = re.sub(r"\s*\(\d{4}\)\s*$", "", str(item["title"])).strip()
            meta = MetaInfo(title=str(getattr(torrent, "title", "") or getattr(media, "title", "") or ""))
            meta.type = MediaType.MOVIE
            return Context(meta_info=meta, media_info=media, torrent_info=torrent)
        except Exception:
            return None

    def _enqueue_download(self, media: MediaInfo, context: Context,
                          channel: Any = None, userid: Any = None,
                          source: str = "random") -> bool:
        queue = self._load_download_queue()
        tmdb_id = str(media.tmdb_id)
        if any(str(item.get("tmdb_id")) == tmdb_id for item in queue):
            logger.info(f"电影已在顺序下载队列，忽略重复入队和重复通知：{media.title_year}")
            return False
        try:
            if tmdb_id in self._mp_active_movie_ids(DownloadChain().downloading() or []):
                logger.info(f"MoviePilot 已在下载，电影不再入队：{media.title_year}")
                return False
        except Exception as err:
            # 入队本身不会向下载器添加任务。MoviePilot/下载器的瞬时查询故障
            # 不应让候选永久丢失；真正提交前仍会再次核验去重。
            logger.warning(
                f"暂不能核对 MoviePilot 下载，仍保留到等候队列："
                f"{media.title_year}：{type(err).__name__}: {err}"
            )
        queue.append({
            "key": hashlib.sha1(f"{tmdb_id}|{datetime.now().isoformat()}".encode()).hexdigest()[:12],
            "tmdb_id": media.tmdb_id,
            "title": media.title_year,
            "source": source,
            "torrent_identity": self._torrent_identity(context),
            "cached_context": self._serialize_context_for_queue(media, context),
            "channel": channel.value if hasattr(channel, "value") else channel,
            "userid": userid,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "attempts": 0,
        })
        self.save_data(self._download_queue_key, queue)
        logger.info(f"已加入顺序下载队列：{media.title_year}，当前等候 {len(queue)} 部")
        return True

    def _record_download(self, media: MediaInfo, download_id: Any,
                         source: str = "random", display_title: str = "") -> None:
        history = self._load_download_history()
        history.append({
            "record_uid": secrets.token_hex(16),
            "tmdb_id": media.tmdb_id,
            "title": display_title or media.title_year,
            "media_title": media.title,
            "year": media.year,
            "download_id": str(download_id or ""),
            "source": source,
            "submitted_at": datetime.now().isoformat(timespec="seconds"),
        })
        self._save_download_history(history)
        self._append_plugin_log("年度下载" if source == "annual" else "提交下载",
                                f"{media.title_year} 已提交到 MoviePilot，任务 {download_id}")

    def reconcile_download_completions(self) -> int:
        """以下载器的完成记录为准；已移除种子的任务由成功整理记录兜底。"""
        if not self._enabled:
            return 0
        history = self._load_stats_history()
        timezone = pytz.timezone(settings.TZ)
        now = datetime.now(tz=timezone)
        recent = now - timedelta(days=2)
        candidates = [item for item in history if item.get("download_id") and (
            not item.get("download_completed_at") or (
                item.get("download_completion_source") == "transfer" and
                (self._parse_history_time(item.get("submitted_at"), timezone) or now) >= recent
            )
        )]
        if not candidates:
            return 0
        hashes = list({str(item["download_id"]).strip().lower() for item in candidates})
        completed = {}
        # qB 原始接口提供 completion_on，避免午夜附近的任务被归入错误日期。
        try:
            module = ModuleManager().get_running_module("QbittorrentModule")
            for server in (module.get_instances() if module else {}).values():
                for torrent in server.get_completed_torrents(ids=hashes) or []:
                    torrent_hash = str(torrent.get("hash") or "").strip().lower()
                    if not torrent_hash:
                        continue
                    try:
                        finished = int(torrent.get("completion_on") or 0)
                    except (TypeError, ValueError):
                        finished = 0
                    completed[torrent_hash] = (
                        datetime.fromtimestamp(finished, tz=timezone).isoformat(timespec="seconds")
                        if finished > 0 else now.isoformat(timespec="seconds"),
                        "qb" if finished > 0 else "observed",
                    )
        except Exception as err:
            logger.warning(f"读取 qB 已完成任务失败：{type(err).__name__}")
        # 其他下载器没有统一的完成时间字段；仅在真实进度为 100% 时记录检测时间。
        unresolved = [torrent_hash for torrent_hash in hashes if torrent_hash not in completed]
        if unresolved:
            try:
                for torrent in DownloadChain().list_torrents(
                    hashs=unresolved, include_all_tags=True
                ) or []:
                    torrent_hash = str(getattr(torrent, "hash", "") or "").strip().lower()
                    progress = float(getattr(torrent, "progress", 0) or 0)
                    state = str(getattr(torrent, "state", "") or "").lower()
                    if torrent_hash and state == "completed" and (progress >= 99.9 or progress == 1):
                        completed[torrent_hash] = (now.isoformat(timespec="seconds"), "observed")
            except Exception as err:
                logger.warning(f"读取下载器完成状态失败：{type(err).__name__}")
        if not completed:
            return 0
        # 网络请求期间可能新增下载，必须在保存前重新读取，避免覆盖新记录。
        history = self._load_stats_history()
        changed = 0
        changed_items = []
        for item in history:
            result = completed.get(str(item.get("download_id") or "").strip().lower())
            if not result:
                continue
            finished_at, source = result
            if item.get("download_completed_at") and source != "qb":
                continue
            if item.get("download_completed_at") == finished_at and item.get("download_completion_source") == source:
                continue
            item["download_completed_at"] = finished_at
            item["download_completion_source"] = source
            changed += 1
            changed_items.append(item)
        if changed:
            self._save_reconciled_history(changed_items)
            logger.info(f"插件下载完成核验：更新 {changed} 部")
        return changed

    def reconcile_mp_transfer_results(self, all_pending: bool = False) -> int:
        """按插件提交的种子 hash 核对 MP 整理成功/失败记录。"""
        if not self._enabled:
            return 0
        history = self._load_stats_history()
        timezone = pytz.timezone(settings.TZ)
        cutoff = datetime.now(tz=timezone) - timedelta(days=3)
        candidates = [item for item in history if item.get("download_id") and not item.get("organized_at")
                      and item.get("status") != "identity_conflict"
                      and (all_pending or (self._parse_history_time(
                          item.get("download_completed_at") or item.get("submitted_at"), timezone
                      ) or cutoff) >= cutoff)]
        if not candidates:
            return 0
        oper = TransferHistoryOper()
        results = {}
        for torrent_hash in {str(item["download_id"]).strip().lower() for item in candidates}:
            try:
                rows = oper.list_by_hash(torrent_hash) or []
                successful = [row for row in rows if getattr(row, "status", None) is True]
                failed = [row for row in rows if getattr(row, "status", None) is False]
                if successful:
                    results[torrent_hash] = ("success", min(successful, key=lambda row: str(getattr(row, "date", "") or "")))
                elif failed:
                    results[torrent_hash] = ("failed", max(failed, key=lambda row: str(getattr(row, "date", "") or "")))
            except Exception as err:
                logger.warning(f"查询 MoviePilot 整理记录失败：{torrent_hash[:12]}：{err}")
        if not results:
            return 0
        # 查询期间可能新增记录，避免覆盖新的插件下载历史。
        history = self._load_stats_history()
        changed = 0
        changed_items = []
        for item in history:
            result = results.get(str(item.get("download_id") or "").strip().lower())
            if not result or item.get("organized_at"):
                continue
            outcome, row = result
            timestamp = self._parse_history_time(getattr(row, "date", None), timezone)
            if outcome == "success":
                if not timestamp:
                    continue
                expected_tmdb_id = str(item.get("tmdb_id") or "").strip()
                actual_tmdb_id = str(getattr(row, "tmdbid", None) or "").strip()
                if expected_tmdb_id and actual_tmdb_id and expected_tmdb_id != actual_tmdb_id:
                    actual_title = str(getattr(row, "title", "") or f"TMDB {actual_tmdb_id}").strip()
                    actual_year = str(getattr(row, "year", "") or "").strip()
                    if actual_year and actual_year not in actual_title:
                        actual_title = f"{actual_title} ({actual_year})"
                    item["status"] = "identity_conflict"
                    item["identity_conflict_at"] = datetime.now(tz=timezone).isoformat(timespec="seconds")
                    item["expected_tmdb_id"] = expected_tmdb_id
                    item["actual_tmdb_id"] = actual_tmdb_id
                    item["actual_title"] = actual_title
                    item["quarantine_path"] = ""
                    changed += 1
                    changed_items.append(item)
                    detail = (
                        f"目标：{item.get('title') or f'TMDB {expected_tmdb_id}'}\n"
                        f"实际整理：{actual_title}\n"
                        f"TMDB：{expected_tmdb_id} -> {actual_tmdb_id}\n"
                        "处理：轮询发现错片，已停止入库；请检查本地整理目录"
                    )
                    self._append_plugin_log("识别冲突", detail, level="error")
                    self._send_telegram_direct(title="MoviePilot 识别冲突，已停止入库", text=detail)
                    continue
                title = str(getattr(row, "title", "") or "").strip()
                year = str(getattr(row, "year", "") or "").strip()
                if title:
                    item["title"] = f"{title} ({year})" if year and year not in title else title
                    item["media_title"] = title
                    item["year"] = year
                item["organized_at"] = timestamp.isoformat(timespec="seconds")
                item.pop("organize_failed_at", None)
                item.pop("organize_error", None)
                if not item.get("download_completed_at"):
                    item["download_completed_at"] = item["organized_at"]
                    item["download_completion_source"] = "transfer"
                if not item.get("emby_ingested_at"):
                    item["status"] = "organized"
                changed += 1
                changed_items.append(item)
            else:
                failed_at = (timestamp or datetime.now(tz=timezone)).isoformat(timespec="seconds")
                reason = str(getattr(row, "errmsg", "") or "").strip()[:300]
                if item.get("organize_failed_at") == failed_at and item.get("organize_error") == reason:
                    continue
                item["organize_failed_at"] = failed_at
                item["organize_error"] = reason
                item["status"] = "organize_failed"
                changed += 1
                changed_items.append(item)
        if changed:
            self._save_reconciled_history(changed_items)
            logger.info(f"插件电影 MoviePilot 整理结果核对：更新 {changed} 条")
        return changed

    def _submit_download(self, media: MediaInfo, context: Context,
                         channel: Any = None, userid: Any = None,
                         username: str = "智能下载电影资源_惹咪之北",
                         origin: str = "random", display_title: str = "") -> Tuple[bool, Optional[str]]:
        with self._submission_lock:
            return self._submit_download_checked(media, context, channel, userid, username, origin, display_title)

    def _submit_download_checked(self, media: MediaInfo, context: Context,
                         channel: Any = None, userid: Any = None,
                         username: str = "智能下载电影资源_惹咪之北",
                         origin: str = "random", display_title: str = "") -> Tuple[bool, Optional[str]]:
        if not self._enabled:
            return False, '插件已关闭，未提交下载'
        target = str(media.tmdb_id or '')
        identified = getattr(context, 'media_info', None)
        if not target.isdigit() or str(getattr(identified, 'tmdb_id', '') or '') != target:
            return False, '资源识别与目标 TMDB ID 不一致，未提交下载'
        if not enough_seeders(getattr(context, 'torrent_info', None), self._min_seeders):
            return False, f'种子做种人数不足 {self._min_seeders} 人或站点未提供人数，未提交下载'
        if any(str(row.get('tmdb_id') or '') == target and row.get('status') != 'identity_conflict'
               for row in self._load_stats_history()):
            return False, '本插件已有该影片的下载记录，未重复提交'
        try:
            logger.info(f"提交下载阶段[1/3 查库]：{media.title_year}")
            if self._already_in_library(media):
                return False, 'Emby 已入库，未重复下载'
        except Exception as err:
            logger.error(
                f"提交下载阶段[1/3 查库]失败：{media.title_year}："
                f"{type(err).__name__}: {err}", exc_info=True
            )
            return False, '提交前实时查库失败，未下载：' + type(err).__name__
        if self._disk_guard_blocks_new():
            return False, "硬盘保护中，候选已保留等候，不向 qB 添加新种子"
        try:
            logger.info(f"提交下载阶段[2/3 查重]：{media.title_year}")
            active_ids = self._mp_active_movie_ids(DownloadChain().downloading() or [])
        except Exception as err:
            logger.error(
                f"提交下载阶段[2/3 查重]失败：{media.title_year}："
                f"{type(err).__name__}: {err}", exc_info=True
            )
            return False, f"暂不能核对 MoviePilot 正在下载任务：{type(err).__name__}"
        if str(media.tmdb_id or "") in active_ids:
            self._remove_queued_movie(media.tmdb_id, "MoviePilot 已在下载")
            return False, "该影片已由 MoviePilot 下载，未重复提交"
        torrent_content = None
        try:
            torrent_content = self._prefetch_mteam_torrent(context)
            if not torrent_content:
                torrent_content, _, _ = DownloadChain().download_torrent(
                    context.torrent_info, channel=channel,
                    source=self.__class__.__name__, userid=userid,
                )
            if not isinstance(torrent_content, bytes):
                return False, "未取得可核对的种子文件，未自动下载"
            _, file_list = TorrentHelper().get_fileinfo_from_torrent_content(torrent_content)
            _t_obj = getattr(context, 'torrent_info', None)
            _t_imdb = str(getattr(_t_obj, 'imdbid', '') or getattr(_t_obj, 'media_id', '') or '').strip().lower()
            _m_imdb = str(getattr(media, 'imdb_id', '') or '').strip().lower()
            _imdb_ok = bool(_m_imdb and _m_imdb.startswith('tt') and _t_imdb == _m_imdb)
            preflight_error = validate_movie_files(file_list, media.year, imdb_matched=_imdb_ok)
            if preflight_error:
                torrent_title = str(getattr(context.torrent_info, "title", "") or "")
                self._append_plugin_log("种子预检拦截", f"{media.title_year}：{preflight_error}；{torrent_title}")
                return False, preflight_error
        except Exception as err:
            logger.error(
                f"提交下载阶段[3/3 种子预检]失败：{media.title_year}："
                f"{type(err).__name__}: {err}", exc_info=True
            )
            return False, f"种子预检失败，未下载：{type(err).__name__}: {err}"
        try:
            logger.info(f"提交下载阶段[3/3 添加任务]：{media.title_year}")
            download_id, error = DownloadChain().download_single(
                context=context,
                channel=channel,
                source=self.__class__.__name__,
                userid=userid,
                username=username,
                label="MOVIEPILOT,智能下载电影",
                torrent_content=torrent_content,
                return_detail=True,
            )
        except Exception as err:
            trace_text = traceback.format_exc()
            logger.error(
                f"提交下载阶段[3/3 添加任务]失败：{media.title_year}："
                f"{type(err).__name__}: {err}\n{trace_text}"
            )
            return False, f"MoviePilot 添加下载任务异常：{type(err).__name__}: {err}"
        if not download_id:
            return False, error or "未知错误"
        self._set_torrent_category(str(download_id), self._torrent_category)
        self._record_download(media, download_id, source=origin, display_title=display_title)
        self._remove_queued_movie(media.tmdb_id)
        return True, None

    def _set_torrent_category(self, download_id: str, category: str) -> bool:
        """为本插件提交的 qBittorrent 种子设置独立分类（不设分类保存路径，避免移动文件）。"""
        if not download_id or not category:
            return False
        try:
            from app.helper.downloader import DownloaderHelper
            services = DownloaderHelper().get_services(type_filter="qbittorrent")
            svc_list = list(services.values()) if isinstance(services, dict) else list(services or [])
        except Exception as err:
            logger.debug(f"获取 qBittorrent 下载器实例失败，跳过分类设置：{err}")
            return False
        updated = False
        for svc in svc_list:
            inst = getattr(svc, "instance", None)
            qbc = getattr(inst, "qbc", None)
            if not inst or not qbc:
                continue
            try:
                # 多下载器时优先确认该 hash 在当前 qB 实例内
                try:
                    found = qbc.torrents_info(torrent_hashes=download_id)
                    if not found and len(svc_list) > 1:
                        continue
                except Exception:
                    pass
                try:
                    qbc.torrents_create_category(name=category, save_path="")
                except Exception:
                    pass
                if hasattr(inst, "set_torrent_category"):
                    if inst.set_torrent_category(download_id, category):
                        updated = True
                else:
                    qbc.torrents_set_category(category=category, torrent_hashes=download_id)
                    updated = True
            except Exception as err:
                logger.warning(f"设置种子分类 {category} 失败（{download_id[:8]}）：{err}")
        return updated

    @staticmethod
    def _prefetch_mteam_torrent(context: Context) -> Any:
        """兼容馒头新版 genDlToken：接口要求表单正文，MP 核心旧实现使用查询参数。"""
        torrent = getattr(context, "torrent_info", None)
        enclosure = str(getattr(torrent, "enclosure", "") or "")
        if not enclosure.startswith("[") or "]" not in enclosure:
            return None
        encoded, request_url = enclosure[1:].split("]", 1)
        request_config = json.loads(base64.b64decode(encoded.encode("utf-8")).decode("utf-8"))
        if "genDlToken" not in request_url or str(request_config.get("method") or "").lower() != "post":
            return None
        # genDlToken 新接口只接受 application/x-www-form-urlencoded。站点配置
        # 中可能还带着旧接口的 application/json；若原样继承，即使 data=...
        # 传入表单，requests 仍会声明 JSON，馒头便返回空/非 JSON 页面。
        headers = dict(request_config.get("header") or {})
        for header_name in list(headers):
            if str(header_name).lower() in {"content-type", "content-length"}:
                headers.pop(header_name, None)
            elif str(header_name).lower() == "user-agent" and not str(headers.get(header_name) or "").strip():
                # MoviePilot 的馒头站点可以不填 UA；其 enclosure 仍会生成
                # "User-Agent": ""。馒头 API 对空 UA 返回 302 到 Google，
                # 而同一 API Key 使用正常 UA 可成功生成下载地址。
                headers.pop(header_name, None)
        direct_session = requests.Session()
        direct_session.trust_env = False
        response = RequestUtils(
            ua=getattr(torrent, "site_ua", None),
            cookies=getattr(torrent, "site_cookie", None) if request_config.get("cookie") else None,
            headers=headers,
            # 馒头 API 在本机可直连。继承 MoviePilot 全局代理时，此环境会被
            # 代理到 Google HTML 页面，导致 HTTP 200 但无法解析下载凭证。
            proxies=None,
            session=direct_session,
        ).post_res(
            request_url,
            data=request_config.get("params") or {},
            allow_redirects=False,
            raise_exception=True,
        )
        if not response:
            raise RuntimeError("馒头接口无响应")
        if 300 <= int(getattr(response, "status_code", 0) or 0) < 400:
            raise RuntimeError(f"馒头接口重定向：{response.headers.get('location') or '未知地址'}")
        try:
            payload = response.json()
        except Exception as err:
            snippet = str(getattr(response, "text", "") or "").strip().replace("\n", " ")[:240]
            raise RuntimeError(
                f"馒头接口返回非 JSON（HTTP {getattr(response, 'status_code', '?')}）：{snippet or type(err).__name__}"
            ) from err
        value: Any = payload
        for key in str(request_config.get("result") or "data").split("."):
            value = value.get(key) if isinstance(value, dict) else None
            if not value:
                break
        if not value:
            raise RuntimeError(str(payload.get("message") or "馒头接口未返回下载地址"))
        _, content, _, _, error = TorrentHelper().download_torrent(
            url=str(value),
            cookie=None,
            ua=getattr(torrent, "site_ua", None) or settings.USER_AGENT,
            proxy=False,
            cache_invalid=False,
        )
        if not content:
            raise RuntimeError(error or "种子文件内容为空")
        logger.info(f"馒头新版下载凭证兼容成功：{getattr(torrent, 'title', '')}")
        return content

    def process_download_queue(self) -> None:
        """每分钟清理重复候选，并分别按随机与年度的独立空位补位。"""
        if not self._enabled:
            return
        # 年度队列不能因随机扫描占用 _running_lock 而饿死。实际 PT 请求由
        # _pt_request_lock 与 PTCoordinator 串行和限速；提交前仍会复查入库/下载。
        if self._disk_guard_blocks_new():
            queue_count = len(self._load_download_queue())
            now_mono = time.monotonic()
            if queue_count and now_mono - getattr(self, "_last_disk_guard_queue_log", 0.0) >= 1800:
                self._last_disk_guard_queue_log = now_mono
                logger.info(f"硬盘保护中：保留 {queue_count} 部 MoviePilot 候选等候，不添加新种子")
            return
        if not self._queue_lock.acquire(blocking=False):
            return
        try:
            self._retire_exhausted_random_queue()
            queue = self._load_download_queue()
            if not queue:
                return
            if time.time() < float(self.get_data(self._pt_cooldown_key) or 0):
                return
            try:
                active_torrents = DownloadChain().downloading() or []
            except Exception as err:
                logger.warning(f"等候队列暂不能核对 MoviePilot 下载：{type(err).__name__}")
                return
            active_movie_ids = self._mp_active_movie_ids(active_torrents)
            history = self._load_stats_history()
            submitted_movie_ids = {str(row.get("tmdb_id")) for row in history
                                   if row.get("tmdb_id") and row.get("status") != "identity_conflict"}
            annual_active, non_annual_active = self._active_download_counts(active_torrents, history)
            annual_slots = max(0, self._annual_max_active_downloads - annual_active)
            annual_now = time.time()
            annual_usage = [stamp for stamp in (self.get_data(getattr(self, "_pt_annual_request_log_key", "mteam_annual_attempts_24h")) or [])
                            if isinstance(stamp, (int, float)) and annual_now - 86400 < stamp <= annual_now]
            if len(annual_usage) >= self._pt_annual_daily_limit:
                annual_slots = 0
            non_annual_slots = (max(0, self._max_active_downloads - non_annual_active)
                                if self._random_download_enabled else 0)
            # 复用 10 分钟内 Emby 快照，避免每分钟补位都全量拉取 Emby；实际提交下载前仍会实时单部复查。
            library = self._library_snapshot_for_scan(force=False)
            emby_ids = set(library["tmdb_ids"]) if library else set()
            retained = [item for item in queue if str(item.get("tmdb_id") or "")
                        not in (emby_ids | active_movie_ids | submitted_movie_ids)]
            if len(retained) != len(queue):
                self.save_data(self._download_queue_key, retained)
                self._append_plugin_log("队列去重", f"Emby 已入库或 MoviePilot 已有下载记录/正在下载，移除 {len(queue) - len(retained)} 条同片等候任务")
                queue = retained
            if not queue:
                return
            if annual_slots <= 0 and non_annual_slots <= 0:
                logger.info(f"下载队列等待中：随机电影 {non_annual_active}/{self._max_active_downloads}，"
                            f"年度 {annual_active}/{self._annual_max_active_downloads}，等候 {len(queue)}")
                return
            if not library:
                logger.warning("等候队列暂停补位：Emby 目录暂不可核对，避免重复下载")
                return

            remaining = list(queue)
            submitted = 0
            annual_submitted = 0
            non_annual_submitted = 0
            annual_attempts = 0
            # 单个候选通常会经历“严格规则 + 降级匹配”两次 PT 查询；若在一次
            # 调度里把整条队列搜完，任务可能占住 APScheduler 数小时，后续每
            # 分钟补位全部因 max_instances=1 被跳过。每轮只消费少量候选并在
            # 下一分钟继续，既能快速换片，也不会对 PT 站造成突发查询。
            queue_started_at = time.monotonic()
            queue_attempts = 0
            # 加快换片补位速度：提高单轮候选查询预算与时间窗，并严格拆分新队列与无资源复查两条通道。
            queue_attempt_budget = max(2, min(4, annual_slots + non_annual_slots))
            queue_runtime_budget = 110.0
            # 通道 1（高优先级）：从未搜过的新加入等候下载任务（resource_misses == 0）
            # 通道 2（低优先级）：已无资源 1 次、等待第 2 次复查的任务（resource_misses > 0）
            # 两者完全隔离排序，确保无资源复查绝不插队、不影响新加入的等候下载。
            annual_fresh = [item for item in queue if item.get("source") == "annual" and int(item.get("resource_misses") or 0) == 0]
            annual_recheck = sorted(
                (item for item in queue if item.get("source") == "annual" and int(item.get("resource_misses") or 0) > 0),
                key=lambda row: (int(row.get("resource_misses") or 0), str(row.get("last_resource_check") or "")),
            )
            random_fresh = [item for item in queue if item.get("source") != "annual" and int(item.get("resource_misses") or 0) == 0]
            random_recheck = sorted(
                (item for item in queue if item.get("source") != "annual" and int(item.get("resource_misses") or 0) > 0),
                key=lambda row: (int(row.get("resource_misses") or 0), str(row.get("last_resource_check") or "")),
            )
            # 队列也必须遵守扫描阶段写下的影片级冷却；非年度候选若已在无资源冷却名单中，直接移出避免死卡队列。
            miss_scope = self._scan_scope()
            blocked_misses = {
                str(row.get("tmdb_id")): row
                for row in (self.get_data(self._search_misses_key) or [])
                if isinstance(row, dict) and miss_policy.is_blocked(row, miss_scope)
            }
            blocked_non_annual = [
                item for item in queue
                if item.get("source") != "annual" and str(item.get("tmdb_id") or "") in blocked_misses
            ]
            if blocked_non_annual:
                blocked_keys = {item.get("key") for item in blocked_non_annual}
                queue = [item for item in queue if item.get("key") not in blocked_keys]
                remaining = list(queue)
                self.save_data(self._download_queue_key, queue)
                self._append_plugin_log(
                    "队列清理",
                    f"已在无资源名单（不再自动重搜），自动移出 {len(blocked_non_annual)} 条等候任务",
                )
                random_fresh = [item for item in random_fresh if item.get("key") not in blocked_keys]
                random_recheck = [item for item in random_recheck if item.get("key") not in blocked_keys]
                if not queue:
                    return
            annual_first = self.get_data(self._queue_annual_first_key) is not False
            self.save_data(self._queue_annual_first_key, not annual_first)
            fresh_ordered = interleave_candidates(annual_fresh, random_fresh, annual_first)
            recheck_ordered = interleave_candidates(annual_recheck, random_recheck, annual_first)
            # 若存在待处理的新加入随机等候任务，则本轮先专注跑新任务，避免被无资源复查抢占时间窗
            has_pending_fresh_random = any(
                str(row.get("tmdb_id") or "") not in blocked_misses for row in random_fresh
            )
            ordered = fresh_ordered + recheck_ordered
            recheck_attempts = 0
            # 只处理本次进入函数时已有的项目，失败项留到下一分钟，防止同轮反复重试。
            for item in ordered:
                is_recheck_item = int(item.get("resource_misses") or 0) > 0
                if is_recheck_item:
                    if not item.get("source") == "annual" and has_pending_fresh_random and queue_attempts > 0:
                        break
                    if recheck_attempts >= 2:
                        continue
                if (queue_attempts >= queue_attempt_budget
                        or time.monotonic() - queue_started_at >= queue_runtime_budget):
                    logger.info(
                        f"下载队列本轮到达快速轮转上限：已查询 {queue_attempts} 部，"
                        f"耗时 {int(time.monotonic() - queue_started_at)} 秒；剩余候选下一分钟继续")
                    break
                is_annual = item.get("source") == "annual"
                if is_annual and annual_submitted >= annual_slots:
                    continue
                if not is_annual and non_annual_submitted >= non_annual_slots:
                    continue
                if is_annual and (not self._annual_dispatch_enabled or annual_submitted >= self._annual_dispatch_count
                                  or annual_attempts >= self._annual_dispatch_count * 2):
                    continue
                if str(item.get("tmdb_id") or "") in blocked_misses:
                    continue
                if item.get("last_resource_check"):
                    try:
                        checked = datetime.fromisoformat(str(item["last_resource_check"]))
                        min_gap = min(int(self._push_interval_minutes or 30), 20)
                        if datetime.now(tz=checked.tzinfo) - checked < timedelta(minutes=min_gap):
                            continue
                    except (TypeError, ValueError, OverflowError):
                        pass
                # 限额和站点故障不算影片无资源，也不进入影片级指数退避。
                transient_error = str(item.get("last_error") or "")
                rate_limited = "安全额度" in transient_error or "限流" in transient_error
                if item.get("last_attempt") and not rate_limited and transient_error != "所选站点中没有符合规则的资源":
                    try:
                        last_attempt = datetime.fromisoformat(str(item["last_attempt"]))
                        retry_minutes = min(15 * 2 ** min(max(int(item.get("attempts") or 1) - 1, 0), 4), 240)
                        if datetime.now(tz=last_attempt.tzinfo) - last_attempt < timedelta(minutes=retry_minutes):
                            continue
                    except (TypeError, ValueError, OverflowError):
                        pass
                if not any(row.get("key") == item.get("key") for row in remaining):
                    continue
                queue_attempts += 1
                if is_recheck_item:
                    recheck_attempts += 1
                if is_annual:
                    annual_attempts += 1
                try:
                    cached_ctx = self._restore_context_from_queue(item)
                    if cached_ctx is not None:
                        if (is_annual and not self._annual_dispatch_enabled) or (not is_annual and not self._random_download_enabled):
                            continue
                        ok_cached, err_cached = self._submit_download(
                            cached_ctx.media_info, cached_ctx,
                            channel=None, userid=item.get("userid"),
                            username="智能电影推荐队列",
                            origin=item.get("source") or "random",
                            display_title=str(item.get("title") or ""),
                        )
                        if ok_cached:
                            remaining = self._load_download_queue()
                            submitted += 1
                            if is_annual:
                                annual_submitted += 1
                            else:
                                non_annual_submitted += 1
                            # 命中缓存 0 搜索直提，不计入本轮 PT 搜索次数
                            queue_attempts = max(0, queue_attempts - 1)
                            logger.info(f"顺序下载队列命中缓存 0 搜索直提：{item.get('title')}")
                            continue
                        logger.info(f"队列缓存种子直提失败（{err_cached}），回退重新搜索：{item.get('title')}")
                    if is_annual:
                        self._append_plugin_log("年度下载", f"正在查询 {item.get('title')} 的 PT 资源（本次补位 {annual_attempts}/{self._annual_dispatch_count * 2}）")
                    outcome = self._search_outcome(
                        int(item["tmdb_id"]), keyword_index=int(item.get("resource_keyword_index") or 0),
                        purpose="annual" if is_annual else "random")
                    results = outcome.contexts
                    context = next(
                        (ctx for ctx in results if self._torrent_identity(ctx) == item.get("torrent_identity")),
                        results[0] if results else None,
                    )
                    if not context:
                        remaining = self._load_download_queue()
                        current = next((row for row in remaining if row.get("key") == item.get("key")), None)
                        if not current:
                            continue
                        current["resource_misses"] = int(current.get("resource_misses") or 0) + 1
                        current["resource_keyword_index"] = int(current.get("resource_keyword_index") or 0) + 1
                        current["last_resource_check"] = datetime.now().isoformat(timespec="seconds")
                        current["last_error"] = "所选站点中没有符合规则的资源"
                        current["attempts"] = 0
                        current.pop("last_attempt", None)
                        # 冷却而不是永久封存：类型由搜索阶段返回，过期后自动重试。
                        miss_kind = outcome.kind or miss_policy.NO_RELEASE
                        miss_detail = outcome.detail or "所选站点中没有符合规则的资源"
                        should_move_to_card = (not is_annual) and current["resource_misses"] >= 1
                        miss = self._record_search_miss(
                            SimpleNamespace(tmdb_id=int(item["tmdb_id"]),
                                            title=str(current.get("title") or ""),
                                            title_year=str(current.get("title") or ""),
                                            release_date=current.get("release_date") or "",
                                            year=current.get("year") or ""),
                            "annual" if is_annual else "random",
                            miss_kind,
                            miss_detail,
                            add_to_no_resource_card=True,
                            item_key=str(current.get("key") or ""),
                        )
                        bucket_label = "新电影无资源" if miss.get("is_new_movie") else "随机无资源"
                        if should_move_to_card:
                            remaining = [row for row in remaining if row.get("key") != item.get("key")]
                            self._append_plugin_log(
                                "随机下载", f"{current.get('title')} 首次无资源，已移入「{bucket_label}」列表（不再自动重搜）")
                        else:
                            self._append_plugin_log(
                                "年度下载", f"{current.get('title')} 未找到资源，已记录到无资源列表")
                        self.save_data(self._download_queue_key, remaining)
                        continue
                    media = context.media_info
                    if (is_annual and not self._annual_dispatch_enabled) or (not is_annual and not self._random_download_enabled):
                        continue
                    # 首选种子可能是合集；同一轮已搜索到的其他种子可直接接替，
                    # 不必让队列下一分钟再查一遍 PT 且反复撞到同一错误资源。
                    ordered = [context] + [ctx for ctx in results if ctx is not context]
                    ok, error = False, None
                    for candidate_context in ordered[:5]:
                        ok, error = self._submit_download(
                            candidate_context.media_info, candidate_context,
                            channel=None, userid=item.get("userid"),
                            username="智能电影推荐队列",
                            origin=item.get("source") or "random",
                            display_title=str(item.get("title") or ""),
                        )
                        if ok or not error or not any(
                            marker in error for marker in ("种子含", "种子没有", "种子文件清单", "正片文件年份")
                        ):
                            break
                    if not ok:
                        raise RuntimeError(error or "提交失败")
                    # _submit_download 已从共享队列移除同片任务；不能再用进入函数时的旧快照覆盖。
                    remaining = self._load_download_queue()
                    submitted += 1
                    if is_annual:
                        annual_submitted += 1
                    else:
                        non_annual_submitted += 1
                    logger.info(f"顺序下载队列已提交：{item.get('title')}")
                except PTSearchUnavailable as err:
                    # 站点级故障影响整轮搜索；只记一次，等下一轮再尝试，不能刷满所有候选的重试次数。
                    logger.warning(f"下载队列本轮暂停搜索：{err}")
                    self._append_plugin_log("年度下载" if is_annual else "资源查询", f"站点暂不可用，本轮补位暂停：{err}", "warning")
                    break
                except Exception as err:
                    # 提交时如发现 MP 刚开始下载，同片等候项已被清除，不得用旧快照写回来。
                    remaining = self._load_download_queue()
                    current = next((row for row in remaining if row.get("key") == item.get("key")), None)
                    if not current:
                        continue
                    err_text = str(err)[:300]
                    is_preflight = any(
                        marker in err_text for marker in ("种子含", "种子没有", "种子文件清单", "正片文件年份")
                    )
                    current["attempts"] = int(current.get("attempts") or 0) + 1
                    current["last_error"] = err_text
                    current["last_attempt"] = datetime.now().isoformat(timespec="seconds")
                    if is_preflight and not is_annual and current["attempts"] >= 2:
                        remaining = [row for row in remaining if row.get("key") != item.get("key")]
                        self._record_search_miss(
                            SimpleNamespace(tmdb_id=int(item["tmdb_id"]),
                                            title=str(current.get("title") or ""),
                                            title_year=str(current.get("title") or ""),
                                            release_date=current.get("release_date") or "",
                                            year=current.get("year") or ""),
                            "random",
                            miss_policy.FILTERED,
                            err_text,
                        )
                        self._append_plugin_log(
                            "随机下载",
                            f"{current.get('title')} 连续预检拦截（{err_text}），已退出等候队列并进入冷却",
                            "warning",
                        )
                    else:
                        self._report_error("年度下载" if is_annual else "随机下载",
                                           f"顺序下载队列提交失败：{item.get('title')}：{err}")
                    # 后续候选若成功，会重新读取队列并保存；先落盘以免覆盖本片的重试状态。
                    self.save_data(self._download_queue_key, remaining)
                    # 影片级失败不阻挡队列后面的候选。
            self.save_data(self._download_queue_key, remaining)
            if submitted:
                logger.info(f"下载队列本轮提交 {submitted} 部，剩余 {len(remaining)} 部")
        finally:
            self._queue_lock.release()
            if self._annual_dispatch_enabled:
                self.save_data(
                    self._annual_last_check_key,
                    datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
                )

    def _load_suppressed(self) -> Dict[str, dict]:
        value = self.get_data(self._suppressed_key)
        return value if isinstance(value, dict) else {}

    def _load_daily_messages(self) -> List[dict]:
        value = self.get_data(self._daily_messages_key)
        return value if isinstance(value, list) else []

    @staticmethod
    def _normalize_admin(value: Any) -> str:
        return str(value or "").strip().lstrip("@").lower()

    def _telegram_admins(self) -> set:
        if self._telegram_admins_override:
            raw = self._telegram_admins_override.replace(";", ",")
            return {self._normalize_admin(item) for item in raw.split(",") if item.strip()}
        admins = set()
        notifications = self.systemconfig.get(SystemConfigKey.Notifications) or []
        for notification in notifications:
            if not isinstance(notification, dict) or notification.get("type") != "telegram":
                continue
            config = notification.get("config") or {}
            raw = str(config.get("TELEGRAM_ADMINS") or "").replace(";", ",")
            admins.update(self._normalize_admin(item) for item in raw.split(",") if item.strip())
        return admins

    def _is_telegram_admin(self, userid: Any, username: Any = None) -> bool:
        admins = self._telegram_admins()
        candidates = {self._normalize_admin(userid), self._normalize_admin(username)} - {""}
        return bool(admins and candidates.intersection(admins))

    @staticmethod
    def _telegram_module():
        return ModuleManager().get_running_module("TelegramModule")

    @staticmethod
    def _is_telegram_token(value: str) -> bool:
        parts = str(value or "").split(":", 1)
        return len(parts) == 2 and parts[0].isdigit() and bool(parts[1])

    def _stop_custom_telegram_bot(self) -> None:
        with self._custom_telegram_lock:
            bot = self._custom_telegram_bot
            self._custom_telegram_bot = None
            self._custom_telegram_token = ""
            self._custom_telegram_thread = None
            if bot:
                try:
                    bot.stop_polling()
                except Exception:
                    pass

    def _configure_custom_telegram_bot(self) -> None:
        """独立 Token 自行接收按钮；MoviePilot 已配置的 Token 复用原实例。"""
        if not self._telegram_enabled:
            self._stop_custom_telegram_bot()
            return
        token = self._telegram_source if self._is_telegram_token(self._telegram_source) else ""
        module = self._telegram_module()
        if token and module:
            for conf in module.get_configs().values():
                if str((conf.config or {}).get("TELEGRAM_TOKEN") or "") == token:
                    token = ""
                    break
        with self._custom_telegram_lock:
            if token and self._custom_telegram_bot and self._custom_telegram_token == token:
                return
        self._stop_custom_telegram_bot()
        if not token:
            return
        try:
            bot = TeleBot(token, threaded=False)

            @bot.callback_query_handler(
                func=lambda call: str(call.data or "").startswith(
                    f"[PLUGIN]{self.__class__.__name__}|"
                )
            )
            def handle_plugin_button(call):
                if self._custom_telegram_bot is not bot:
                    return
                try:
                    bot.answer_callback_query(call.id)
                    self.message_action(SimpleNamespace(event_data={
                        "plugin_id": self.__class__.__name__,
                        "text": str(call.data).split("|", 1)[1],
                        "channel": MessageChannel.Telegram,
                        "source": "__custom_telegram__",
                        "userid": str(call.from_user.id),
                        "username": getattr(call.from_user, "username", None),
                        "original_message_id": call.message.message_id,
                        "original_chat_id": str(call.message.chat.id),
                    }))
                except Exception as err:
                    self._report_error("Telegram 控制", f"处理插件专用 Telegram 按钮失败：{err}")

            @bot.message_handler(commands=["start", "smartmovie", "smartcontrol", "smartstatus", "smartdisk", "help"])
            def handle_plugin_command(message):
                if self._custom_telegram_bot is not bot:
                    return
                user = getattr(message, "from_user", None)
                chat_id = str(getattr(message.chat, "id", ""))
                userid = getattr(user, "id", None)
                username = getattr(user, "username", None)
                command = str(getattr(message, "text", "") or "").split(maxsplit=1)[0]
                command = command.split("@", 1)[0].lower()
                if command == "/help":
                    self._show_telegram_help(chat_id, userid, username)
                elif command == "/smartcontrol":
                    self._show_telegram_controls(chat_id, userid, username)
                elif command == "/smartdisk":
                    self._show_telegram_disk(chat_id, userid, username)
                elif command == "/smartstatus":
                    self._show_telegram_status(chat_id, userid, username)
                else:
                    self._show_telegram_menu(chat_id, userid, username)

            # 独立机器人专供本插件使用；把命令注册到 Telegram 原生菜单，
            # 首次点 Open 发出的 /start 也能直接打开统计菜单。
            try:
                bot.set_my_commands([
                    telegram_types.BotCommand("start", "打开智能电影管理菜单"),
                    telegram_types.BotCommand("smartmovie", "查看下载统计和当前状态"),
                    telegram_types.BotCommand("smartcontrol", "控制随机与年度任务"),
                    telegram_types.BotCommand("smartstatus", "查看任务与队列状态"),
                    telegram_types.BotCommand("smartdisk", "查看硬盘使用和剩余"),
                    telegram_types.BotCommand("help", "查看中文命令说明"),
                ])
                bot.set_chat_menu_button(menu_button=telegram_types.MenuButtonCommands())
            except Exception as err:
                # 命令列表设置失败也不能妨碍机器人接收 /start 和 /help。
                logger.warning(f"Telegram 命令菜单注册失败，继续启动消息接收：{err}")

            def poll():
                try:
                    bot.infinity_polling(skip_pending=False, long_polling_timeout=20)
                except Exception as err:
                    self._report_error("Telegram", f"插件专用 Telegram 接收服务停止：{err}", notify=False)

            thread = threading.Thread(target=poll, daemon=True, name="SmartMoviePushTelegram")
            with self._custom_telegram_lock:
                self._custom_telegram_bot = bot
                self._custom_telegram_token = token
                self._custom_telegram_thread = thread
            thread.start()
        except Exception as err:
            self._report_error("Telegram", f"启动插件专用 Telegram 机器人失败：{err}", notify=False)

    def _telegram_delivery_warning(self) -> str:
        target = self._telegram_target()
        if not target:
            return "尚未设置通知频道 Chat ID"
        if self._is_telegram_token(self._telegram_source) and self._custom_telegram_bot:
            try:
                bot = self._custom_telegram_bot
                member = bot.get_chat_member(target, bot.get_me().id)
                if member.status not in {"administrator", "creator", "member"}:
                    return "机器人没有加入目标频道"
                if member.status == "administrator" and getattr(member, "can_post_messages", True) is False:
                    return "机器人没有频道发布权限"
                return ""
            except Exception:
                return "机器人无法访问目标频道，请先将机器人加入频道并授予发布权限"
        if self._telegram_source and not self._is_telegram_token(self._telegram_source):
            module = self._telegram_module()
            if not module or self._telegram_source not in module.get_configs():
                return "机器人实例名不存在"
        return ""

    def _send_with_custom_bot(self, bot: TeleBot, **kwargs) -> Optional[dict]:
        target = str(kwargs.get("userid") or self._telegram_target() or "")
        if not target:
            return None
        title = str(kwargs.get("title") or "")
        text = str(kwargs.get("text") or "")
        is_html = kwargs.get("parse_mode") == "HTML"
        caption = f"<b>{html.escape(title)}</b>\n{text if is_html else html.escape(text)}".strip()
        link = kwargs.get("link")
        if link:
            caption += f'\n<a href="{html.escape(str(link), quote=True)}">查看详情</a>'
        markup = None
        if kwargs.get("buttons"):
            markup = telegram_types.InlineKeyboardMarkup()
            for row in kwargs["buttons"]:
                markup.row(*[
                    telegram_types.InlineKeyboardButton(
                        text=str(button["text"]), callback_data=str(button["callback_data"])
                    ) for button in row
                ])
        try:
            image = kwargs.get("image")
            if image and len(caption) <= 1024:
                try:
                    sent = bot.send_photo(target, image, caption=caption,
                                          parse_mode="HTML", reply_markup=markup)
                except Exception:
                    sent = bot.send_message(target, caption, parse_mode="HTML",
                                            reply_markup=markup, disable_web_page_preview=True)
            else:
                sent = bot.send_message(target, caption, parse_mode="HTML",
                                        reply_markup=markup, disable_web_page_preview=True)
            return {"success": True, "message_id": sent.message_id, "chat_id": sent.chat.id}
        except Exception as err:
            self._report_error("Telegram", f"插件专用 Telegram 发送失败：{err}", notify=False)
            return None

    def _send_telegram_direct(self, **kwargs) -> Tuple[Optional[str], Optional[dict]]:
        """直接调用现有 Telegram 实例，以便保存消息 ID 供午夜精确撤回。"""
        if not self._telegram_enabled:
            return None, None
        module = self._telegram_module()
        if self._is_telegram_token(self._telegram_source):
            if self._custom_telegram_bot:
                result = self._send_with_custom_bot(self._custom_telegram_bot, **kwargs)
                return ("__custom_telegram__", result) if result else (None, None)
            if module:
                for source, conf in module.get_configs().items():
                    if str((conf.config or {}).get("TELEGRAM_TOKEN") or "") == self._telegram_source:
                        client = module.get_instance(conf.name)
                        try:
                            result = client.send_msg(**kwargs) if client else None
                        except Exception as err:
                            logger.error(
                                f"Telegram 通知发送失败（不影响下载流程）："
                                f"{type(err).__name__}: {err}", exc_info=True
                            )
                            result = None
                        return (source, result) if result and result.get("success") else (None, None)
            return None, None
        if not module:
            return None, None
        configs = module.get_configs()
        if self._telegram_source:
            conf = configs.get(self._telegram_source)
            candidates = [(self._telegram_source, conf)] if conf else []
        else:
            candidates = list(configs.items())
        for source, conf in candidates:
            if not conf:
                continue
            client = module.get_instance(conf.name)
            if not client:
                continue
            try:
                result = client.send_msg(**kwargs)
            except Exception as err:
                logger.error(
                    f"Telegram 通知发送失败（不影响下载流程）："
                    f"{type(err).__name__}: {err}", exc_info=True
                )
                continue
            if result and result.get("success"):
                return source, result
        return None, None

    def backfill_douban_tmdb_mappings(self, batch_size: int = 40) -> int:
        """后台低速为豆瓣片库中未映射 TMDB ID 的影片补齐 tmdb_id，提升 Emby 匹配率与出队速度。"""
        if not self._enabled:
            return 0
        try:
            db = self._get_douban_db()
            unmapped = db.list_unmapped_movies(limit=batch_size)
        except Exception as err:
            logger.debug(f"豆瓣片库 TMDB 映射补全跳过：{err}")
            return 0
        if not unmapped:
            return 0
        domain = str(getattr(settings, "TMDB_API_DOMAIN", "api.themoviedb.org") or "api.themoviedb.org").strip()
        api_key = str(getattr(settings, "TMDB_API_KEY", "") or "").strip()
        if not api_key:
            return 0
        mapped = 0
        for row in unmapped:
            title = str(row.get("title") or "").strip()
            year = int(row.get("year") or 0)
            did = str(row.get("douban_id") or "").strip()
            if not title or not did:
                continue
            try:
                params = {"api_key": api_key, "language": "zh-CN", "query": title, "include_adult": "false"}
                if year >= 1900:
                    params["year"] = year
                res = RequestUtils(timeout=12, proxies=settings.PROXY).get_res(
                    f"https://{domain}/3/search/movie", params=params
                )
                results = (res.json() or {}).get("results") if (res and res.status_code == 200) else []
                if not results and year >= 1900:
                    params.pop("year", None)
                    res2 = RequestUtils(timeout=12, proxies=settings.PROXY).get_res(
                        f"https://{domain}/3/search/movie", params=params
                    )
                    results = (res2.json() or {}).get("results") if (res2 and res2.status_code == 200) else []
                best = None
                norm_target = _normalize_douban_title(title)
                for cand in (results or [])[:5]:
                    c_rel = str(cand.get("release_date") or "")[:4]
                    c_yr = int(c_rel) if c_rel.isdigit() else 0
                    if year >= 1900 and c_yr >= 1900 and abs(c_yr - year) > 2:
                        continue
                    c_t = _normalize_douban_title(cand.get("title") or "")
                    c_ot = _normalize_douban_title(cand.get("original_title") or "")
                    if c_t == norm_target or c_ot == norm_target or not best:
                        best = cand
                        if c_t == norm_target:
                            break
                if best and best.get("id"):
                    db.update_tmdb_mapping(
                        douban_id=did,
                        tmdb_id=int(best["id"]),
                        original_title=str(best.get("original_title") or ""),
                        release_date=str(best.get("release_date") or ""),
                    )
                    mapped += 1
            except Exception:
                pass
            time.sleep(0.25)
        if mapped:
            logger.info(f"豆瓣片库后台补全 TMDB 映射完成：本轮新增映射 {mapped}/{len(unmapped)} 部")
        return mapped

    def _delete_telegram_message(self, source: Optional[str], message_id: Any, chat_id: Any) -> bool:
        if source == "__custom_telegram__" and self._custom_telegram_bot and message_id:
            try:
                return bool(self._custom_telegram_bot.delete_message(chat_id, int(message_id)))
            except Exception as err:
                err_l = str(err).lower()
                if "message to delete not found" in err_l or "message can't be deleted" in err_l:
                    logger.debug(f"Telegram 旧消息已不存在或不可撤回，静默清理：{message_id}")
                    return True
                logger.warning(f"删除插件专用 Telegram 消息失败：{err}")
                return False
        module = self._telegram_module()
        if not module or not message_id:
            return False
        conf = module.get_config(source) if source else None
        client = module.get_instance(conf.name) if conf else None
        return bool(client and client.delete_msg(message_id=int(message_id), chat_id=chat_id))

    def _record_daily_message(self, key: Optional[str], media: MediaInfo,
                              source: Optional[str], result: Optional[dict], auto_downloaded: bool) -> None:
        if not result or not result.get("message_id"):
            return
        records = self._load_daily_messages()
        records.append({
            "key": key,
            "tmdb_id": str(media.tmdb_id),
            "title": media.title_year,
            "source": source,
            "message_id": result.get("message_id"),
            "chat_id": result.get("chat_id"),
            "sent_at": datetime.now().isoformat(timespec="seconds"),
            "auto_downloaded": bool(auto_downloaded),
        })
        self.save_data(self._daily_messages_key, records[-1000:])

    def _remove_daily_record(self, key: str) -> None:
        records = [item for item in self._load_daily_messages() if str(item.get("key")) != str(key)]
        self.save_data(self._daily_messages_key, records)

    def _delete_download_messages(self, tmdb_id: Any) -> Tuple[int, int]:
        """删除指定影片仍保留在 Telegram 中的全部插件推送消息。"""
        target = str(tmdb_id or "")
        if not target:
            return 0, 0
        retained = []
        deleted = 0
        failed = 0
        for item in self._load_daily_messages():
            if str(item.get("tmdb_id") or "") != target:
                retained.append(item)
                continue
            if self._delete_telegram_message(
                source=item.get("source"),
                message_id=item.get("message_id"),
                chat_id=item.get("chat_id"),
            ):
                deleted += 1
            else:
                # 删除失败时保留记录，午夜清理会再次尝试。
                retained.append(item)
                failed += 1
        self.save_data(self._daily_messages_key, retained)
        return deleted, failed

    @eventmanager.register(EventType.TransferComplete)
    def transfer_complete(self, event: Event):
        """MoviePilot 整理（移动改名/刮削）完成瞬间：实时标记豆瓣片库已入库，并更新本插件下载记录状态。"""
        data = event.event_data or {}
        media = data.get("mediainfo")
        # 无论来源是不是本插件，只要 MP 完成了该电影的移动改名整理，立刻在豆瓣片库标记已入库，防止下一轮重复下载
        try:
            mt = getattr(media, "type", None) if media else None
            tid_val = getattr(media, "tmdb_id", None) if media else None
            if tid_val and (mt is None or mt == MediaType.MOVIE or str(mt) in ("电影", "MediaType.MOVIE", "movie")):
                self._get_catalog_db().mark_in_emby(tmdb_id=int(tid_val), in_emby=1)
                pruned = self._prune_ingested_no_resource({str(int(tid_val))})
                if pruned:
                    self._append_plugin_log("无资源自动清理", f"影片 TMDB {int(tid_val)} 已整理入库，已自动移出无资源列表")
        except Exception as err:
            logger.debug(f"TransferComplete 实时标记豆瓣片库跳过：{err}")
        download_hash = str(data.get("download_hash") or "").strip().lower()
        if not download_hash:
            return
        history = self._load_download_history()
        history_item = next(
            (item for item in reversed(history)
             if str(item.get("download_id") or "").strip().lower() == download_hash),
            None,
        )
        # TransferComplete 是全局事件；哈希不属于插件时绝不能统计或清理消息。
        if not history_item:
            return
        expected_tmdb_id = str(history_item.get("tmdb_id") or "").strip()
        actual_tmdb_id = str(getattr(media, "tmdb_id", None) or "").strip() if media else ""
        tmdb_id = expected_tmdb_id or actual_tmdb_id
        if expected_tmdb_id and actual_tmdb_id and expected_tmdb_id != actual_tmdb_id:
            actual_title = getattr(media, "title_year", None) if media else f"TMDB {actual_tmdb_id}"
            # 一个合集种子可整理出多部电影，共用同一下载哈希。哈希只证明任务
            # 属于插件，不能证明当前整理文件就是当初请求的那一部；不能挪走目录。
            self._append_plugin_log(
                "同种子其他影片",
                f"种子原目标 {history_item.get('title') or expected_tmdb_id}；"
                f"本次整理 {actual_title}。已保留文件，未按哈希判错或移动。",
            )
            return
        title = getattr(media, "title_year", None) if media else None
        if title:
            history_item["title"] = str(title)
        if media:
            history_item["media_title"] = str(getattr(media, "title", "") or "")
            history_item["year"] = str(getattr(media, "year", "") or "")
        history_item["organized_at"] = datetime.now(
            tz=pytz.timezone(settings.TZ)
        ).isoformat(timespec="seconds")
        history_item.pop("organize_failed_at", None)
        history_item.pop("organize_error", None)
        if not history_item.get("download_completed_at"):
            history_item["download_completed_at"] = history_item["organized_at"]
            history_item["download_completion_source"] = "transfer"
        history_item["status"] = "organized"
        self._save_download_history(history)
        self._append_plugin_log("整理完成", f"{history_item.get('title') or f'TMDB {tmdb_id}'} 等待 Emby 入库")
        deleted, failed = self._delete_download_messages(tmdb_id)
        if deleted or failed:
            logger.info(
                f"影片整理完成，清理 Telegram 推送：TMDB {tmdb_id}，"
                f"已删除 {deleted} 条，待重试 {failed} 条"
            )

    @staticmethod
    def _emby_media_info(item: dict) -> Optional[MediaInfo]:
        title = str(item.get("media_title") or "").strip()
        year = str(item.get("year") or "").strip()
        if not title:
            display = str(item.get("title") or "").strip()
            match = re.fullmatch(r"(.+?)\s*\((\d{4})\)", display)
            title = match.group(1).strip() if match else display
            year = year or (match.group(2) if match else "")
        if not title or title.startswith("TMDB "):
            return None
        try:
            tmdb_id = int(item.get("tmdb_id"))
        except (TypeError, ValueError):
            tmdb_id = None
        return MediaInfo(type=MediaType.MOVIE, title=title, year=year,
                         tmdb_id=tmdb_id)

    @staticmethod
    def _emby_index_for_server(config: dict) -> Tuple[dict, dict]:
        """一次分页读取 Emby 电影索引；避免逐部查询造成午夜统计积压。"""
        host = str(config.get("host") or "").rstrip("/")
        apikey = str(config.get("apikey") or "")
        if not host or not apikey:
            raise ValueError("Emby 地址或 API Key 缺失")
        by_tmdb = {}
        by_title_year = {}
        start = 0
        page_size = 10000
        with requests.Session() as client:
            while True:
                response = client.get(
                    f"{host}/emby/Items",
                    params={
                        "IncludeItemTypes": "Movie",
                        "Recursive": "true",
                        "Fields": "ProviderIds,ProductionYear,OriginalTitle,Path",
                        "StartIndex": start,
                        "Limit": page_size,
                        "api_key": apikey,
                    },
                    timeout=(10, 45),
                )
                response.raise_for_status()
                payload = response.json()
                movies = payload.get("Items") or []
                for movie in movies:
                    if not isinstance(movie, dict) or not movie.get("Id"):
                        continue
                    provider_ids = movie.get("ProviderIds") or {}
                    tmdb_id = next(
                        (str(value) for key, value in provider_ids.items()
                         if str(key).lower() == "tmdb" and value), ""
                    )
                    if tmdb_id:
                        by_tmdb.setdefault(tmdb_id, movie)
                    year = str(movie.get("ProductionYear") or "")
                    if year:
                        for raw_t in (
                            movie.get("Name"),
                            movie.get("OriginalTitle"),
                            SmartMoviePush._extract_filename_title(movie.get("Path")),
                        ):
                            t_norm = " ".join(str(raw_t or "").casefold().split())
                            if t_norm:
                                by_title_year.setdefault((t_norm, year), movie)
                start += len(movies)
                total = int(payload.get("TotalRecordCount") or 0)
                if not movies or start >= total:
                    break
        return by_tmdb, by_title_year

    def _remember_library_snapshot(self, indexes: list, server_names: list) -> None:
        """只保存所有已启用 Emby 均成功读取的完整快照；不依赖同步中的 MP 表。"""
        tmdb_ids = set()
        title_years = set()
        for _, by_tmdb, by_title_year in indexes:
            tmdb_ids.update(by_tmdb)
            title_years.update(by_title_year)
        if not tmdb_ids and not title_years:
            return
        with self._library_snapshot_lock:
            self._library_snapshot = {
                "servers": tuple(sorted(str(name) for name in server_names)),
                "tmdb_ids": tmdb_ids,
                "title_years": title_years,
            }
            self._library_snapshot_time = time.monotonic()

    @staticmethod
    def _extract_filename_title(path_val: Any) -> str:
        """从媒体文件路径/文件名中提取年份前的标准片名，例如 '毒液：最后一舞 (2024) - 2160p.mkv' -> '毒液：最后一舞'。"""
        raw = str(path_val or "").strip()
        if not raw:
            return ""
        base = raw.replace("\\", "/").rsplit("/", 1)[-1]
        stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", base).strip()
        m = re.match(r"^(.+?)\s*[\(\（](?:19|20)\d{2}[\)\）]", stem)
        if m:
            return m.group(1).strip()
        return ""

    def _local_mp_library_snapshot(self) -> Optional[dict]:
        """兜底读取 MoviePilot 本地 mediaserveritem 表中的电影 TMDB ID（兼容 MP v2 与 v3）。"""
        import sqlite3
        db_path = Path(settings.CONFIG_PATH) / "user.db"
        if not db_path.exists():
            return None
        tmdb_ids: set = set()
        title_years: set = set()
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            cur = conn.cursor()
            cols = {r[1] for r in cur.execute("PRAGMA table_info(mediaserveritem)").fetchall()}
            has_orig = "original_title" in cols
            has_path = "path" in cols
            extra_cols = (", original_title" if has_orig else ", ''") + (", path" if has_path else ", ''")
            if "media_id" in cols:
                rows = cur.execute(
                    f"SELECT media_id, title, year, media_source{extra_cols} FROM mediaserveritem "
                    "WHERE item_type IN ('电影', 'movie', 'Movie')"
                ).fetchall()
                for mid, title, year, src, orig_t, mpath in rows:
                    src_l = str(src or "").lower()
                    if mid and (not src_l or "tmdb" in src_l or "themoviedb" in src_l):
                        mid_s = str(mid).strip()
                        if mid_s.isdigit():
                            tmdb_ids.add(mid_s)
                    y_norm = str(year or "")[:4]
                    if y_norm:
                        for raw_t in (title, orig_t, self._extract_filename_title(mpath)):
                            t_norm = " ".join(str(raw_t or "").casefold().split())
                            if t_norm:
                                title_years.add((t_norm, y_norm))
            elif "tmdbid" in cols:
                rows = cur.execute(
                    f"SELECT tmdbid, title, year{extra_cols} FROM mediaserveritem "
                    "WHERE item_type IN ('电影', 'movie', 'Movie')"
                ).fetchall()
                for mid, title, year, orig_t, mpath in rows:
                    if mid:
                        mid_s = str(mid).strip()
                        if mid_s.isdigit():
                            tmdb_ids.add(mid_s)
                    y_norm = str(year or "")[:4]
                    if y_norm:
                        for raw_t in (title, orig_t, self._extract_filename_title(mpath)):
                            t_norm = " ".join(str(raw_t or "").casefold().split())
                            if t_norm:
                                title_years.add((t_norm, y_norm))
            conn.close()
        except Exception as err:
            logger.warning(f"读取 MoviePilot 本地 mediaserveritem 失败：{err}")
            return None
        if not tmdb_ids and not title_years:
            return None
        return {
            "servers": ("mp_local",),
            "tmdb_ids": tmdb_ids,
            "title_years": title_years,
            "source": "mp_local",
        }

    def _library_snapshot_for_scan(self, force: bool = False) -> Optional[dict]:
        """每轮复用最近的 Emby 全量索引；失败时回退到 MP 原有逐部核验。"""
        module = ModuleManager().get_running_module("EmbyModule")
        configs = module.get_configs() if module else {}
        servers = [(name, conf) for name, conf in (configs or {}).items()
                   if getattr(conf, "enabled", False) and getattr(conf, "type", "") == "emby"]
        names = tuple(sorted(str(name) for name, _ in servers))
        if not servers:
            fallback = self._local_mp_library_snapshot()
            if fallback:
                self._append_plugin_log("媒体库索引", f"未启用 Emby 服务器，已使用 MoviePilot 本地媒体库缓存（{len(fallback['tmdb_ids'])} 部电影）", "warning")
                return fallback
            self._append_plugin_log("Emby", "没有已启用的 Emby 服务器，随机和年度补位已暂停", "error")
            return None
        with self._library_snapshot_lock:
            if (not force and self._library_snapshot
                    and self._library_snapshot.get("servers") == names
                    and time.monotonic() - self._library_snapshot_time < 600):
                return self._library_snapshot
        indexes = []
        for name, conf in servers:
            try:
                indexes.append((name, *self._emby_index_for_server(conf.config or {})))
            except Exception as err:
                fallback = self._local_mp_library_snapshot()
                if fallback:
                    self._append_plugin_log("媒体库索引", f"预取 Emby 失败（{name}：{type(err).__name__}），已自动兜底使用 MP 本地媒体库缓存（{len(fallback['tmdb_ids'])} 部电影）", "warning")
                    return fallback
                self._report_error("Emby", f"预取 Emby 电影索引失败：{name}：{type(err).__name__}：{err}；随机和年度补位暂停")
                return None
        if not any(by_tmdb or by_title_year for _, by_tmdb, by_title_year in indexes):
            fallback = self._local_mp_library_snapshot()
            if fallback:
                self._append_plugin_log("媒体库索引", f"Emby 返回空目录，已自动兜底使用 MP 本地媒体库缓存（{len(fallback['tmdb_ids'])} 部电影）", "warning")
                return fallback
            self._report_error("Emby", "Emby 返回空电影目录；随机和年度补位暂停，请检查服务器地址与权限")
            return None
        self._remember_library_snapshot(indexes, list(names))
        try:
            if self._library_snapshot and (self._library_snapshot.get('tmdb_ids') or self._library_snapshot.get('title_years')):
                norm_ty = set()
                for t, y in (self._library_snapshot.get('title_years') or set()):
                    nt = _normalize_douban_title(t)
                    yi = int(str(y)[:4]) if str(y)[:4].isdigit() else 0
                    if nt and yi > 0:
                        norm_ty.add((nt, yi))
                self._get_catalog_db().sync_emby_status(self._library_snapshot.get('tmdb_ids') or set(), norm_ty)
        except Exception as err:
            logger.debug(f'同步本地电影库 Emby 标记跳过：{err}')
        with self._library_snapshot_lock:
            return self._library_snapshot if self._library_snapshot_time and time.monotonic() - self._library_snapshot_time < 600 else None

    @staticmethod
    def _snapshot_has_movie(snapshot: dict, media: MediaInfo) -> bool:
        tmdb_id = str(media.tmdb_id or "")
        if tmdb_id and tmdb_id in snapshot["tmdb_ids"]:
            return True
        # 有 TMDB ID 时不按片名兜底，避免翻拍或同名电影误判。
        if tmdb_id:
            return False
        title = " ".join(str(media.title or "").casefold().split())
        year = str(media.year or "")
        return bool(title and year and (title, year) in snapshot["title_years"])

    def verify_emby_ingestion(self) -> int:
        """每轮重查 Emby 实际目录；已删除的条目不得继续算作入库。"""
        if not self._enabled:
            return 0
        self._last_emby_check_ok = False
        history = self._load_stats_history()
        if not any(item.get("download_completed_at") for item in history):
            self._last_emby_check_ok = True
            return 0
        module = ModuleManager().get_running_module("EmbyModule")
        configs = module.get_configs() if module else {}
        servers = [(name, conf) for name, conf in (configs or {}).items()
                   if getattr(conf, "enabled", False) and getattr(conf, "type", "") == "emby"]
        if not servers:
            self._report_error("Emby", "Emby 入库核验暂不可用：没有已启用的 Emby 服务器")
            return 0
        indexes = []
        for name, conf in servers:
            try:
                by_tmdb, by_title_year = self._emby_index_for_server(conf.config or {})
                indexes.append((name, by_tmdb, by_title_year))
            except Exception as err:
                self._report_error("Emby", f"读取 Emby 电影索引失败：{name}：{type(err).__name__}：{err}")
        if not indexes:
            return 0
        if all(not by_tmdb and not by_title_year for _, by_tmdb, by_title_year in indexes) and any(
            item.get("emby_ingested_at") for item in history
        ):
            self._report_error("Emby", "Emby 返回空电影目录，但插件此前已有入库记录；本轮不清除标记也不发送日报")
            return 0
        all_servers_loaded = len(indexes) == len(servers)
        self._last_emby_check_ok = all_servers_loaded
        if all_servers_loaded:
            self._remember_library_snapshot(indexes, [name for name, _ in servers])
        # 索引请求期间可能新增或更新下载记录，避免用旧快照覆盖它们。
        history = self._load_stats_history()
        now = datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds")
        found = 0
        checked = 0
        changed = False
        changed_items = []
        for item in history:
            if not item.get("download_completed_at"):
                continue
            checked += 1
            item["last_emby_check_at"] = now
            tmdb_id = str(item.get("tmdb_id") or "")
            media = self._emby_media_info(item) if not tmdb_id else None
            fallback = (
                (" ".join(media.title.casefold().split()), str(media.year or ""))
                if media and media.year else None
            )
            for server, by_tmdb, by_title_year in indexes:
                movie = by_tmdb.get(tmdb_id) if tmdb_id else by_title_year.get(fallback)
                if not movie:
                    continue
                if not item.get("emby_ingested_at"):
                    item["emby_ingested_at"] = now
                    found += 1
                    changed = True
                    changed_items.append(item)
                    self._append_plugin_log("Emby 已入库", f"{item.get('title')} 已在 {server} 核实")
                item["status"] = "emby_ingested"
                item["emby_server"] = server
                item["emby_item_id"] = str(movie["Id"])
                break
            else:
                # 还有服务器未响应时不能认定条目已经从全部 Emby 消失。
                if all_servers_loaded and item.pop("emby_ingested_at", None):
                    item.pop("emby_server", None)
                    item.pop("emby_item_id", None)
                    item["status"] = "organized" if item.get("organized_at") else "download_completed"
                    changed = True
                    changed_items.append(item)
                    self._append_plugin_log("Emby 已移除", f"{item.get('title')} 当前不在 Emby，已取消入库标记", "warning")
        if changed:
            self._save_reconciled_history(changed_items)
        logger.info(f"Emby 批量核验完成：已查 {checked} 部，本轮新增确认 {found} 部")
        return found

    @staticmethod
    def _parse_history_time(value: Any, timezone) -> Optional[datetime]:
        try:
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                return timezone.localize(parsed)
            return parsed.astimezone(timezone)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _local_pending_upload_tmdb_ids(upload_root: str = "") -> set:
        """扫描 rclone-manager 监控的待上传目录，找出尚未上传走的电影 TMDB ID。"""
        root = upload_root or os.environ.get("SMARTMOVIEPUSH_UPLOAD_DIR", "/home/mp_guaxiao")
        if not root or not os.path.isdir(root):
            return set()
        video_exts = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg", ".iso"}
        pending = set()
        try:
            for dirpath, _, filenames in os.walk(root):
                match = re.search(r"\{tmdb-(\d+)\}", dirpath, re.IGNORECASE)
                if not match:
                    continue
                if any(os.path.splitext(name)[1].lower() in video_exts for name in filenames):
                    pending.add(match.group(1))
        except Exception:
            return pending
        return pending

    @staticmethod
    def _format_daily_movie_rows(items: List[dict], start_index: int = 1,
                                 pending_upload_ids: Optional[set] = None) -> str:
        if not items:
            return "本日没有本插件提交下载的电影。"
        upload_ids = pending_upload_ids or set()
        rows = []
        for index, item in enumerate(items, start_index):
            movie_title = item.get("title") or f"TMDB {item.get('tmdb_id', '')}"
            tmdb_id = str(item.get("tmdb_id") or "")
            if item.get("emby_ingested_at"):
                stage = ""
            elif item.get("organized_at"):
                stage = "🔵 待上传" if (tmdb_id and tmdb_id in upload_ids) else "🟣 待入库"
            elif item.get("organize_failed_at"):
                stage = "🔴 刮削失败"
            elif item.get("download_completed_at"):
                stage = "🟡 待刮削"
            else:
                stage = "🟠 下载中"
            rows.append(f"{index}. {movie_title}{'  ' + stage if stage else ''}")
        return "\n".join(rows)

    def send_daily_completion_summary(self) -> None:
        """以昨日插件提交的任务为总账，逐项核对下载、整理和 Emby。"""
        if not self._enabled:
            return
        timezone = pytz.timezone(settings.TZ)
        now = datetime.now(tz=timezone)
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=1)
        summary_date = start.strftime("%Y.%m.%d")
        previous = self.get_data(self._daily_summary_key) or {}
        if previous.get("date") == summary_date and previous.get("direct_success"):
            return

        self.reconcile_download_completions()
        # qB 种子已删除时，只有 MP 成功整理记录才能反证下载确实完成；
        # 整理失败记录只标记失败，不能单独充当下载完成凭据。
        self.reconcile_mp_transfer_results(all_pending=True)
        self.verify_emby_ingestion()
        if not getattr(self, "_last_emby_check_ok", False):
            logger.warning("Emby 暂不可用，每日统计暂缓发送，避免将真实入库数误报为 0")
            return
        history = self._load_stats_history()

        submitted = []
        for item in history:
            submitted_at = self._parse_history_time(item.get("submitted_at"), timezone)
            if submitted_at and start <= submitted_at < end:
                submitted.append(item)
        # 总账按插件实际提交的每条任务计数；同一影片提交两次也是两条任务。
        submitted.sort(key=lambda item: str(item.get("submitted_at") or ""))
        pending_upload_ids = self._local_pending_upload_tmdb_ids()
        downloaded_count = sum(1 for item in submitted if item.get("download_completed_at"))
        organized_count = sum(1 for item in submitted if item.get("organized_at"))
        ingested_count = sum(1 for item in submitted if item.get("emby_ingested_at"))
        failed_items = [item for item in submitted if not item.get("organized_at") and item.get("organize_failed_at")]
        awaiting_count = sum(1 for item in submitted if item.get("download_completed_at")
                             and not item.get("organized_at") and not item.get("organize_failed_at"))
        downloading_count = len(submitted) - downloaded_count
        waiting_upload_count = sum(
            1 for item in submitted if item.get("organized_at") and not item.get("emby_ingested_at")
            and str(item.get("tmdb_id") or "") in pending_upload_ids
        )
        waiting_emby_count = sum(
            1 for item in submitted if item.get("organized_at") and not item.get("emby_ingested_at")
            and str(item.get("tmdb_id") or "") not in pending_upload_ids
        )
        title = f"📊 {summary_date} · 智能电影日报"
        header_lines = [
            f"插件提交：{len(submitted)} 项",
            f"下载中：{downloading_count} 项",
            f"待刮削：{awaiting_count} 项",
            f"待上传：{waiting_upload_count} 项",
            f"待入库：{waiting_emby_count} 项",
            f"已入库：{ingested_count} 项",
        ]
        if failed_items:
            header_lines.append(f"刮削失败：{len(failed_items)} 项")
        header = "\n".join(header_lines) + "\n"
        footer = "\n无标记=已入库，🟠 下载中，🟡 待刮削，🔵 待上传，🟣 待入库，🔴 刮削失败。"
        # Telegram 单条文本上限为 4096 字符。保守预留标题、分段标记和实体转义空间；
        # 不按固定部数分页，能装下一条就只发送一条，失败影片在名单内直接标记。
        row_limit = max(1000, 3800 - len(title) - len(header) - len(footer))
        rows = [html.escape(self._format_daily_movie_rows([item], index, pending_upload_ids=pending_upload_ids))
                for index, item in enumerate(submitted, 1)] or ["本日没有本插件提交下载的电影。"]
        pages, current, current_length = [], [], 0
        for row in rows:
            extra = len(row) + (1 if current else 0)
            if current and current_length + extra > row_limit:
                pages.append(current)
                current, current_length = [], 0
            current.append(row)
            current_length += len(row) + (1 if current_length else 0)
        if current:
            pages.append(current)
        messages = []
        for page_number, page_rows in enumerate(pages):
            page_label = f"名单 {page_number + 1}/{len(pages)}：\n" if len(pages) > 1 else ""
            messages.append((title, header + page_label + "\n".join(page_rows) + footer))
        sent_pages = min(int(previous.get("sent_pages") or 0), len(messages)) if previous.get("date") == summary_date else 0
        for message_number in range(sent_pages, len(messages)):
            title, body = messages[message_number]
            source, result = self._send_telegram_direct(
                title=title,
                text=body,
                userid=self._telegram_target(),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            if not source or not result:
                self._report_error("Telegram", f"每日电影统计第 {message_number + 1}/{len(messages)} 页未送达 Telegram", notify=False)
                self.save_data(self._daily_summary_key, {
                    "date": summary_date, "count": len(submitted), "downloaded_count": downloaded_count,
                    "organized_count": organized_count, "completed_count": ingested_count,
                    "failed_count": len(failed_items), "awaiting_count": awaiting_count,
                    "sent_pages": message_number, "total_pages": len(messages),
                    "direct_success": False,
                })
                return
            self.save_data(self._daily_summary_key, {
                "date": summary_date, "count": len(submitted), "downloaded_count": downloaded_count,
                "organized_count": organized_count, "completed_count": ingested_count,
                "failed_count": len(failed_items), "awaiting_count": awaiting_count,
                "sent_pages": message_number + 1, "total_pages": len(messages),
                "sent_at": now.isoformat(timespec="seconds"),
                "direct_success": message_number + 1 == len(messages),
            })
        detail = (f"{summary_date} 插件提交 {len(submitted)} 项，下载完成 {downloaded_count} 项，"
                  f"MoviePilot 已整理 {organized_count} 部，整理失败 {len(failed_items)} 部，"
                  f"待整理 {awaiting_count} 部，Emby 已有 {ingested_count} 部")
        if submitted:
            detail += "：" + "、".join(
                f"{item.get('title') or ''}{'（已入库）' if item.get('emby_ingested_at') else ''}"
                for item in submitted
            )
        self._append_plugin_log("每日统计", detail, "success")
        logger.info(f"插件每日下载/入库统计已发送：{detail}")

    def midnight_maintenance(self) -> None:
        if not self._enabled:
            return
        try:
            cnt = self._refresh_no_resource_release_ages(fetch_tmdb=True)
            if cnt:
                self._append_plugin_log("无资源时间刷新", f"凌晨 00:00 已刷新 {cnt} 部无资源影片的上映时长与新老片分类")
        except Exception as err:
            logger.warning(f"凌晨刷新无资源上映时长失败：{err}")
        self.send_daily_completion_summary()
        self.cleanup_daily_messages()

    def cleanup_daily_messages(self) -> None:
        """午夜撤回以前的推荐；未点击的电影同时解除推送去重，可在以后随机再次出现。"""
        today = datetime.now(tz=pytz.timezone(settings.TZ)).date()
        records = self._load_daily_messages()
        pending = self._load_pending()
        pushed = self._load_recent_pushes()
        retained = []
        cleaned = 0
        returned = 0
        for item in records:
            try:
                sent_date = datetime.fromisoformat(str(item.get("sent_at"))).date()
            except (TypeError, ValueError):
                sent_date = today - timedelta(days=1)
            if sent_date >= today:
                retained.append(item)
                continue
            self._delete_telegram_message(
                source=item.get("source"), message_id=item.get("message_id"), chat_id=item.get("chat_id")
            )
            key = item.get("key")
            if key and key in pending:
                pending.pop(key, None)
                pushed.pop(str(item.get("tmdb_id")), None)
                returned += 1
            cleaned += 1
        self.save_data(self._daily_messages_key, retained)
        self.save_data(self._pending_key, pending)
        self.save_data(self._pushed_key, pushed)
        logger.info(f"午夜推荐清理完成：撤回 {cleaned} 条，{returned} 部未点击电影恢复随机推荐资格")

    def _telegram_target(self) -> Optional[str]:
        """读取现有 Telegram 通知配置，不在插件里复制或保存机器人凭据。"""
        if self._telegram_chat_id_override:
            return self._telegram_chat_id_override
        notifications = self.systemconfig.get(SystemConfigKey.Notifications) or []
        for notification in notifications:
            if not isinstance(notification, dict):
                continue
            if notification.get("type") != "telegram" or not notification.get("enabled"):
                continue
            config = notification.get("config") or {}
            chat_id = config.get("TELEGRAM_CHAT_ID")
            if chat_id:
                return str(chat_id)
            admins = str(config.get("TELEGRAM_ADMINS") or "")
            if admins:
                return admins.replace(";", ",").split(",", 1)[0].strip()
        return None

    def _delete_telegram_reply_later(self, source: Optional[str], result: Optional[dict], seconds: int = 10):
        if not source or not result or not result.get("message_id"):
            return
        timer = threading.Timer(seconds, self._delete_telegram_message,
                                args=(source, result["message_id"], result.get("chat_id")))
        timer.daemon = True
        timer.start()

    def _reply_telegram_action(self, title: str, text: str, chat_id: Any, seconds: int = 10) -> None:
        source, result = self._send_telegram_direct(title=title, text=text,
                                                    userid=str(chat_id or self._telegram_target() or ""))
        if not result:
            self._report_error("Telegram", f"Telegram 按钮反馈未送达：{title}", notify=False)
        else:
            self._delete_telegram_reply_later(source, result, seconds=seconds)

    def _show_telegram_menu(self, chat_id: str, userid: Any, username: Any = None) -> None:
        if not self._is_telegram_admin(userid, username):
            self._reply_telegram_action("无操作权限", "只有已配置的 Telegram 管理员可以查看本插件统计。", chat_id)
            return
        prefix = f"[PLUGIN]{self.__class__.__name__}|stats|"
        rows = [
            [("今天", "today"), ("昨天", "yesterday")],
            [("本周", "week"), ("本月", "month")],
            [("上个月", "last_month"), ("今年", "year")],
            [("当前状态", "status"), ("最近运行", "last_run")],
            [("任务控制", "controls"), ("硬盘空间", "disk")],
        ]
        buttons = [[{"text": label, "callback_data": prefix + key} for label, key in row]
                   for row in rows]
        source, result = self._send_telegram_direct(
            title="智能电影插件 · 管理菜单",
            text="请选择统计范围。今天和昨天会附电影名单；其余周期只显示汇总。\n"
                 "按任务提交时间归属周期，下载、整理和 Emby 状态约每 5 分钟核验。",
            userid=chat_id, buttons=buttons,
        )
        if not result:
            self._report_error("Telegram", "Telegram 统计菜单未送达", notify=False)
        else:
            self._delete_telegram_reply_later(source, result)

    def _show_telegram_help(self, chat_id: str, userid: Any, username: Any = None) -> None:
        if not self._is_telegram_admin(userid, username):
            self._reply_telegram_action("无操作权限", "只有已配置的 Telegram 管理员可以使用本插件指令。", chat_id)
            return
        self._reply_telegram_action(
            "智能电影插件 · 命令说明",
            "/start — 打开管理菜单（首次点 Open 自动执行）\n"
            "/smartmovie — 打开统计与状态菜单\n"
             "/smartcontrol — 开始或暂停随机、年度任务\n"
             "/smartstatus — 查看队列与下载状态\n"
             "/smartdisk — 查看硬盘已用、剩余和保护状态\n"
            "/help — 查看这份中文说明\n\n"
            "菜单中可点选今天、昨天、本周、本月、上个月、今年的统计，"
            "以及当前状态和最近运行。只接受已配置管理员的操作。",
            chat_id,
        )

    def _telegram_disk_message(self) -> str:
        path = str(self._disk_guard_path or "/home")
        try:
            usage = shutil.disk_usage(path)
        except (OSError, ValueError) as err:
            return f"无法读取 {html.escape(path)} 的硬盘空间：{html.escape(str(err))}"
        gb = 1024 ** 3
        percent = usage.used / usage.total * 100 if usage.total else 0
        guard = "保护中" if self._disk_guard_blocks_new() else "正常"
        return (f"检测路径：{html.escape(path)}\n"
                f"总容量：{usage.total / gb:.1f} GB\n"
                f"已使用：{usage.used / gb:.1f} GB（{percent:.1f}%）\n"
                f"剩余：{usage.free / gb:.1f} GB\n"
                f"空间保护：{'已启用，' + guard if self._disk_guard_enabled else '未启用'}\n"
                f"停止新增阈值：{self._disk_guard_threshold_gb} GB｜恢复阈值：{self._disk_guard_recover_gb} GB\n"
                "这里只暂停新增下载；已经在下载的任务不会被停止。")

    def _show_telegram_disk(self, chat_id: str, userid: Any, username: Any = None) -> None:
        if not self._is_telegram_admin(userid, username):
            self._reply_telegram_action("无操作权限", "只有 Telegram 管理员可以查看硬盘状态。", chat_id)
            return
        self._reply_telegram_action("智能电影插件 · 硬盘空间", self._telegram_disk_message(), chat_id, seconds=120)

    def _show_telegram_status(self, chat_id: str, userid: Any, username: Any = None) -> None:
        if not self._is_telegram_admin(userid, username):
            self._reply_telegram_action("无操作权限", "只有 Telegram 管理员可以查看任务状态。", chat_id)
            return
        for title, body in self._telegram_stats_messages("status"):
            self._reply_telegram_action(title, body, chat_id, seconds=120)

    def _show_telegram_controls(self, chat_id: str, userid: Any, username: Any = None) -> None:
        if not self._is_telegram_admin(userid, username):
            self._reply_telegram_action("无操作权限", "只有 Telegram 管理员可以控制下载。", chat_id)
            return
        prefix = f"[PLUGIN]{self.__class__.__name__}|control|"
        rows = [
            [("启动随机定时推送" if not self._auto_push else "暂停随机定时推送",
              "push_start" if not self._auto_push else "push_stop")],
            [("启动随机自动下载" if not self._random_download_enabled else "暂停随机自动下载",
              "random_start" if not self._random_download_enabled else "random_stop")],
            [("启动年度下载" if not self._annual_dispatch_enabled else "暂停年度下载",
              "annual_start" if not self._annual_dispatch_enabled else "annual_stop")],
            [("查看状态", "status"), ("查看硬盘", "disk")],
        ]
        buttons = [[{"text": label, "callback_data": prefix + key} for label, key in row]
                   for row in rows]
        source, result = self._send_telegram_direct(
            title="智能电影插件 · 任务控制",
            text=(f"随机定时推送：{'已开启' if self._auto_push else '已暂停'}\n"
                  f"随机自动下载：{'已开启' if self._random_download_enabled else '已暂停'}"
                  f"（下载模式：{'自动' if self._auto_download else '手动确认'}）\n"
                  f"年度下载：{'已开启' if self._annual_dispatch_enabled else '已暂停'}\n"
                  "暂停仅阻止新增自动任务，不停止已经开始的下载；随机手动确认仍可提交。"),
            userid=chat_id, buttons=buttons,
        )
        if result:
            self._delete_telegram_reply_later(source, result, seconds=120)
        else:
            self._report_error("Telegram", "Telegram 任务控制菜单未送达", notify=False)

    def _telegram_control_action(self, key: str) -> str:
        if key not in {"push_start", "push_stop", "random_start", "random_stop", "annual_start", "annual_stop"}:
            return "未知操作，请重新打开 /smartcontrol。"
        start = key.endswith("_start")
        if start and (not self._enabled or self._disk_guard_blocks_new()):
            return "插件已关闭或硬盘保护中，暂不能启动新增任务。"
        if key.startswith("push_"):
            self._auto_push = start
            message = f"随机定时推送已{'启动' if start else '暂停'}。"
        elif key.startswith("random_"):
            self._random_download_enabled = start
            if start:
                self._auto_download = True
            message = f"随机自动下载已{'启动' if start else '暂停'}。"
            if start:
                threading.Thread(target=self.process_download_queue, daemon=True).start()
        else:
            self._annual_dispatch_enabled = start
            message = f"年度下载已{'启动，正在尝试补位' if start else '暂停'}。"
            if start:
                threading.Thread(target=self.process_download_queue, daemon=True).start()
        self.update_config(self._current_config())
        self._append_plugin_log("Telegram 控制", message)
        return message

    @eventmanager.register(EventType.PluginAction)
    def telegram_command_action(self, event: Event) -> None:
        data = event.event_data or {}
        action = data.get("action")
        if action not in {"smartmovietest_menu", "smartmovietest_control", "smartmovietest_status", "smartmovietest_disk"}:
            return
        userid = data.get("user") or data.get("userid")
        username = data.get("username")
        chat_id = str(data.get("chat_id") or data.get("chatid") or userid or "")
        if action == "smartmovietest_control":
            self._show_telegram_controls(chat_id, userid, username)
        elif action == "smartmovietest_status":
            self._show_telegram_status(chat_id, userid, username)
        elif action == "smartmovietest_disk":
            self._show_telegram_disk(chat_id, userid, username)
        else:
            self._show_telegram_menu(chat_id, userid, username)

    @staticmethod
    def _stats_range(period: str, now: datetime) -> Optional[Tuple[datetime, datetime, str, bool]]:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "today":
            return midnight, now, "今天", True
        if period == "yesterday":
            return midnight - timedelta(days=1), midnight, "昨天", True
        if period == "week":
            return midnight - timedelta(days=midnight.weekday()), now, "本周", False
        if period == "month":
            return midnight.replace(day=1), now, "本月", False
        if period == "last_month":
            first = midnight.replace(day=1)
            previous = (first - timedelta(days=1)).replace(day=1)
            return previous, first, "上个月", False
        if period == "year":
            return midnight.replace(month=1, day=1), now, "今年", False
        return None

    def _telegram_stats_messages(self, period: str) -> List[Tuple[str, str]]:
        timezone = pytz.timezone(settings.TZ)
        now = datetime.now(tz=timezone)
        if period == "last_run":
            state = self.get_data(self._run_status_key) or {}
            if not state:
                return [("智能电影插件 · 最近运行", "尚无运行记录。")]
            origin = "手动" if state.get("source") == "manual" else "定时"
            return [("智能电影插件 · 最近运行",
                     f"时间：{state.get('updated_at') or '-'}\n"
                     f"来源：{origin}\n阶段：{state.get('stage') or '-'}\n"
                     f"目标：{state.get('target', 0)}｜站点查询：{state.get('searched', 0)}\n"
                     f"选中：{state.get('selected', 0)}｜已推送：{state.get('sent', 0)}\n"
                     f"说明：{html.escape(str(state.get('detail') or '-'))}")]
        if period == "status":
            active, _ = self._active_download_snapshot()
            breakdown = self._active_download_breakdown()
            annual_occupied = breakdown["annual"]
            random_occupied = breakdown["random"]
            queue = len(self._load_download_queue())
            disk = "保护中" if self._disk_guard_blocks_new() else "正常"
            return [("智能电影插件 · 当前状态",
                     f"插件：{'已开启' if self._enabled else '已关闭'}\n"
                     f"定时推送：{'已开启' if self._auto_push else '已暂停'}\n"
                     f"随机自动下载：{'已启动' if self._random_download_enabled else '已暂停'}"
                     f"｜下载模式：{'自动' if self._auto_download else '手动确认'}\n"
                     f"年度下载：{'已启动' if self._annual_dispatch_enabled else '已暂停'}\n"
                     f"本插件正在下载：{active} 部｜随机电影：{random_occupied}/{self._max_active_downloads}｜年度：{annual_occupied}/{self._annual_max_active_downloads}\n"
                     f"其他任务（不占电影槽位）：{breakdown['external']} 部\n"
                     f"等候下载：{queue}\n硬盘空间保护：{disk}")]
        selected = self._stats_range(period, now)
        if not selected:
            return []
        start, end, label, show_titles = selected
        history = self._load_stats_history()
        items = []
        for item in history:
            submitted_at = self._parse_history_time(item.get("submitted_at"), timezone)
            if submitted_at and start <= submitted_at < end:
                items.append(item)
        items.sort(key=lambda item: str(item.get("submitted_at") or ""))
        pending_upload_ids = self._local_pending_upload_tmdb_ids()
        downloaded = sum(bool(item.get("download_completed_at")) for item in items)
        downloading = len(items) - downloaded
        ingested = sum(bool(item.get("emby_ingested_at")) for item in items)
        failed = sum(bool(item.get("organize_failed_at")) and not item.get("organized_at") for item in items)
        awaiting_scrape = sum(
            bool(item.get("download_completed_at")) and not item.get("organized_at")
            and not item.get("organize_failed_at") for item in items
        )
        waiting_upload = sum(
            bool(item.get("organized_at")) and not item.get("emby_ingested_at")
            and str(item.get("tmdb_id") or "") in pending_upload_ids for item in items
        )
        waiting_emby = sum(
            bool(item.get("organized_at")) and not item.get("emby_ingested_at")
            and str(item.get("tmdb_id") or "") not in pending_upload_ids for item in items
        )
        title = f"📊 {label} · 智能电影插件"
        header_lines = [
            f"{start.strftime('%Y.%m.%d %H:%M')}—{end.strftime('%Y.%m.%d %H:%M')}",
            f"插件提交：{len(items)} 项",
            f"下载中：{downloading} 项",
            f"待刮削：{awaiting_scrape} 项",
            f"待上传：{waiting_upload} 项",
            f"待入库：{waiting_emby} 项",
            f"已入库：{ingested} 项",
        ]
        if failed:
            header_lines.append(f"刮削失败：{failed} 项")
        header = "\n".join(header_lines)
        if len(history) >= 1000:
            oldest = min((parsed for item in history
                          if (parsed := self._parse_history_time(item.get("submitted_at"), timezone))),
                         default=None)
            if oldest and oldest > start:
                header += f"\nℹ️ 可核验记录始于 {oldest.strftime('%Y.%m.%d')}；更早已丢失的任务无法追溯"
        if not show_titles:
            return [(title, header)]
        rows = [html.escape(self._format_daily_movie_rows([item], index, pending_upload_ids=pending_upload_ids))
                for index, item in enumerate(items, 1)] or ["本日没有本插件提交下载的电影。"]
        pages, current, length = [], [], 0
        limit = max(1000, 3800 - len(title) - len(header))
        for row in rows:
            if current and length + len(row) + 1 > limit:
                pages.append(current)
                current, length = [], 0
            current.append(row)
            length += len(row) + 1
        if current:
            pages.append(current)
        return [(title, header + f"\n名单 {index}/{len(pages)}：\n" + "\n".join(page))
                for index, page in enumerate(pages, 1)]

    def _save_pending_context(self, media: MediaInfo, context: Context) -> str:
        torrent = context.torrent_info
        key = hashlib.sha1(
            f"{media.tmdb_id}|{self._torrent_identity(context)}".encode("utf-8")
        ).hexdigest()[:12]
        pending = self._load_pending()
        pending[key] = {
            "tmdb_id": media.tmdb_id,
            "title": media.title,
            "year": media.year,
            "torrent_identity": self._torrent_identity(context),
            "torrent_title": torrent.title,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        if len(pending) > 300:
            pending = dict(list(pending.items())[-300:])
        self.save_data(self._pending_key, pending)
        return key

    def _push_movie(self, media: MediaInfo, context: Context,
                    auto_downloaded: bool = False, queued: bool = False) -> None:
        if self._disk_guard_blocks_new():
            raise RuntimeError("硬盘空间保护中，电影推荐暂停发送")
        torrent = context.torrent_info
        key = None if auto_downloaded or queued else self._save_pending_context(media, context)
        if queued:
            status_text = "状态：⏳ 已加入等候下载队列"
        elif auto_downloaded:
            status_text = "状态：✅ 已提交下载"
        else:
            status_text = "状态：等待手动确认"
        lines = [
            f"<b>{html.escape(media.title_year)}</b>",
            status_text,
            f"评分：{media.vote_average or '暂无'}",
            f"资源：{html.escape(torrent.title or '未知')}",
            f"大小：{StringUtils.format_size(torrent.size) if torrent.size else '未知'}",
            f"做种：{torrent.seeders or 0}",
            "",
            html.escape(media.get_overview_string(max_len=360) or "暂无简介"),
        ]
        buttons = None
        if not auto_downloaded and not queued:
            buttons = [[{
                "text": f"下载 {StringUtils.format_size(torrent.size) if torrent.size else ''}".strip(),
                "callback_data": f"[PLUGIN]{self.__class__.__name__}|download|{key}",
            }, {
                "text": "不再推送此电影",
                "callback_data": f"[PLUGIN]{self.__class__.__name__}|suppress|{key}",
            }]]
        source, result = self._send_telegram_direct(
            title="🎬 智能下载电影资源_惹咪之北",
            text="\n".join(lines),
            image=media.get_poster_image(),
            link=media.detail_link,
            userid=self._telegram_target(),
            parse_mode="HTML",
            disable_web_page_preview=True,
            buttons=buttons,
        )
        if not result:
            raise RuntimeError("Telegram 推送失败或未配置可用实例")
        self._record_daily_message(key, media, source, result, auto_downloaded or queued)

    def _auto_download_movie(self, media: MediaInfo, context: Context,
                             force_queue: bool = False,
                             allow_queue: bool = True,
                             source: str = "random",
                             alternatives: Optional[List[Context]] = None) -> Tuple[bool, bool]:
        if self._disk_guard_blocks_new():
            return False, False
        if source == "random" and not self._random_download_enabled:
            return False, False
        if force_queue:
            if not allow_queue:
                logger.warning(f"立即运行没有可用下载位，跳过且不排队：{media.title_year}")
                return False, False
            if not self._enqueue_download(media, context, source=source):
                return False, False
            try:
                self._push_movie(media, context, queued=True)
            except Exception as err:
                self._report_error(
                    "Telegram", f"{media.title_year} 已入队，但通知失败：{type(err).__name__}: {err}"
                )
            return True, False
        ok, error = self._submit_download(media, context, origin=source)
        if not ok and alternatives and error and any(marker in error for marker in (
                "种子含", "种子没有", "种子文件清单", "正片文件年份", "种子预检失败")):
            # 同一次站点搜索已经返回其他资源时直接尝试，避免把坏种子入队后
            # 再次请求 PT 接口；只对种子内容不合格的情况换种，不掩盖查库等错误。
            for candidate in alternatives[:4]:
                if self._torrent_identity(candidate) == self._torrent_identity(context):
                    continue
                ok, error = self._submit_download(media, candidate, origin=source)
                if ok:
                    context = candidate
                    break
                if not error or not any(marker in error for marker in (
                        "种子含", "种子没有", "种子文件清单", "正片文件年份", "种子预检失败")):
                    break
        if not ok:
            if self._disk_guard_blocks_new():
                return False, False
            # 所有同轮备选都未通过文件预检时，入队只会反复重试坏种子，
            # 还会占掉本轮补位名额；短暂冷却后改搜其他影片。
            if error and any(marker in error for marker in (
                    "种子含", "种子没有", "种子文件清单", "正片文件年份", "种子预检失败")):
                self._record_search_miss(media, source, miss_policy.FILTERED, error)
                self._report_error("随机下载", f"跳过不合格种子 {media.title_year}：{error}")
                return False, False
            if not allow_queue:
                self._report_error("随机下载", f"立即运行提交 {media.title_year} 失败且不排队：{error or '未知错误'}")
                return False, False
            self._report_error("随机下载", f"自动下载 {media.title_year} 暂时失败，转入队列：{error or '未知错误'}")
            if not self._enqueue_download(media, context, source=source):
                return False, False
            try:
                self._push_movie(media, context, queued=True)
            except Exception as err:
                self._report_error(
                    "Telegram", f"{media.title_year} 已入队，但通知失败：{type(err).__name__}: {err}"
                )
            return True, False
        try:
            self._push_movie(media, context, auto_downloaded=True)
        except Exception as err:
            self._report_error(
                "Telegram", f"{media.title_year} 已提交下载，但通知失败：{type(err).__name__}: {err}"
            )
        return True, True

    def run_once(self, limit: Optional[int] = None, test_mode: bool = False,
                 month_task_id: str = ""):
        month_task = self._monthly_task(month_task_id) if month_task_id else None
        if month_task_id and (not month_task or not month_task.get("active")
                              or month_task.get("scan_state") != "complete"):
            return
        source = (f"月份任务 {month_task['year']}-{month_task['month']:02d}" if month_task
                  else "手动立即运行" if test_mode else "定时任务")
        auto_mode = (self._auto_download and self._random_download_enabled) or bool(month_task)
        if not self._enabled:
            self._append_plugin_log(source, "插件已关闭，未执行", "warning")
            logger.info("智能电影推送插件已关闭，本轮不执行")
            return
        if self._disk_guard_blocks_new():
            self._append_plugin_log(source, "硬盘空间保护中，未扫描也未推送", "warning")
            logger.warning("硬盘空间保护中，本轮电影扫描、推荐推送和新增下载全部跳过")
            return
        if not self._running_lock.acquire(blocking=False):
            self._append_plugin_log(source, "已有扫描任务正在运行，本轮跳过", "warning")
            logger.warning("智能电影推送已有任务运行，本轮跳过")
            return
        run_id = datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%m%d-%H%M%S")
        def trace(category: str, message: str, level: str = "info") -> None:
            self._append_plugin_log(category, f"[{run_id}] {message}", level)
        try:
            scan_started_at = time.monotonic()
            scan_time_exhausted = False
            target = max(1, min(int(limit or self._limit), 50))
            trace(source, f"开始执行；目标 {target} 部，下载模式 {'自动' if auto_mode else '手动'}，站点 {self._site_ids}，每轮最多查询 {self._max_searches} 部")
            self._set_run_status(run_id, source, "读取 TMDB 候选", "正在读取月份名单" if month_task else "正在获取热门、近期、经典与随机电影", target=target, selected=0, searched=0, sent=0)
            pushed = self._load_recent_pushes()
            pushed_ids = set(pushed)
            no_resource_ids = {str(item.get("tmdb_id")) for item in self._load_no_resource()}
            if month_task:
                # 月份任务可以反复续跑，历史提交与等待队列必须永久排除，不能只依赖 30 天推送去重。
                pushed_ids.update(
                    str(item.get("tmdb_id")) for item in self._load_stats_history()
                    if item.get("tmdb_id") and item.get("status") != "identity_conflict"
                )
                pushed_ids.update(str(item.get("tmdb_id")) for item in self._load_download_queue() if item.get("tmdb_id"))
            suppressed_ids = set(self._load_suppressed())
            scan_history = self._load_scan_cache(include_expired=True)
            scan_cache = self._load_scan_cache()
            search_scope = self._scan_scope()
            self._set_run_status(run_id, source, "读取媒体库索引", "批量获取 Emby 电影目录", target=target, selected=0, searched=0, sent=0)
            library_snapshot = self._library_snapshot_for_scan()
            if library_snapshot:
                src_label = "MP 本地库兜底" if library_snapshot.get("source") == "mp_local" else "Emby 内存索引"
                trace("媒体库索引", f"已载入 {len(library_snapshot['tmdb_ids'])} 个 TMDB ID（{src_label}）；候选获取阶段即直接排除已入库影片")
            else:
                trace("媒体库索引", "完整媒体库索引暂不可用，自动下载暂缓，避免重复提交", "warning")
                if auto_mode:
                    return
            try:
                active_mp_ids = self._mp_active_movie_ids(DownloadChain().downloading() or [])
            except Exception as err:
                active_mp_ids = set()
                trace("下载核对", f"MoviePilot 正在下载列表暂不可用：{type(err).__name__}", "warning")
            with self._queue_lock:
                queued_ids = {
                    str(q.get("tmdb_id"))
                    for q in (self._load_download_queue() or [])
                    if isinstance(q, dict) and q.get("tmdb_id")
                }
            exclude_ids = set(pushed_ids) | set(suppressed_ids) | set(no_resource_ids) | set(active_mp_ids) | queued_ids
            if library_snapshot:
                exclude_ids.update(library_snapshot.get("tmdb_ids") or set())
            buckets = ({"monthly": [MediaInfo(tmdb_info=item["info"])
                                    for item in month_task.get("candidates") or [] if item.get("info")]
                       } if month_task else self._candidate_buckets(scan_history, exclude_ids=exclude_ids))
            trace("候选获取", "；".join(f"{name} {len(items)} 部" for name, items in buckets.items()))
            if month_task:
                plans = [("monthly", target)]
            else:
                rules = self._normalize_bucket_rules(self._bucket_rules)
                plans = [
                    (r["key"], min(int(r.get("count") or 0), target))
                    for r in rules
                    if r.get("enabled", True) and int(r.get("count") or 0) > 0
                ]
            selected: List[Tuple[MediaInfo, Context]] = []
            # 定时自动下载不能等整轮 PT 搜索全部结束后才提交。M-Team 查询带有
            # 站点保护间隔，一轮 20 部可能持续很久；旧逻辑在扫描中途重启时会
            # 丢掉已经命中的结果，前端也会长时间只看到少量旧候选。
            # 现在每命中一部就立即提交（有空位）或写入等候队列（无空位），
            # 并立即持久化。手动测试和年度任务仍保留原来的批处理语义。
            stream_auto = bool(auto_mode and not month_task)
            stream_handled_ids = set()
            stream_sent = 0
            stream_submitted = 0
            stream_slots = 0
            if stream_auto:
                with self._queue_lock:
                    _, stream_active = self._active_download_counts()
                    stream_slots = max(0, self._max_active_downloads - stream_active)
                trace("下载补位", f"启用命中即提交；当前占用 {stream_active}/{self._max_active_downloads}，可立即提交 {stream_slots} 部")
            attempted = set()
            stats = {
                "tmdb": len({str(getattr(media, "douban_id", "") or getattr(media, "tmdb_id", "")) for values in buckets.values() for media in values}),
                "pushed": 0, "suppressed": 0, "cached": 0, "library": 0,
                "searched": 0, "no_resource": 0, "errors": 0,
            }
            site_unavailable = False

            self._round_pt_budget = None if (month_task or test_mode) else {"used": 0, "limit": int(self._max_searches)}
            sub_tmdb_ids, sub_douban_ids, sub_title_years = self._active_mp_subscribed_sets()

            def try_bucket(items: List[MediaInfo], wanted: int) -> int:
                nonlocal site_unavailable, scan_time_exhausted, stream_sent, stream_submitted
                bucket_sent = 0
                bucket_searched = 0
                for media in items:
                    if site_unavailable or scan_time_exhausted:
                        break
                    if not month_task and not test_mode and scan_budget_exhausted(scan_started_at, time.monotonic()):
                        scan_time_exhausted = True
                        trace("扫描轮转", "本轮搜索已达到 8 分钟预算；保留候选，下轮从其他分组继续", "warning")
                        break
                    if month_task_id and not (self._monthly_task(month_task_id) or {}).get("active"):
                        break
                    if self._disk_guard_blocks_new():
                        logger.warning("扫描期间触发硬盘保护，停止本轮电影搜索")
                        break
                    if (stream_sent if stream_auto else len(selected)) >= target:
                        break
                    if not month_task and not test_mode and bucket_searched >= wanted:
                        break
                    if (month_task or test_mode) and bucket_sent >= wanted:
                        break
                    if isinstance(self._round_pt_budget, dict) and self._round_pt_budget["used"] >= self._round_pt_budget["limit"]:
                        break
                    excl_country = self._is_excluded_country_movie(media)
                    if excl_country:
                        trace("国家排除", f"{media.title_year}：命中排除国家「{excl_country}」，自动跳过（不消耗 PT 额度）")
                        continue
                    # 豆瓣片库候选按需精准映射到 TMDB/IMDb（命中缓存 0 次请求；映射失败跳过，绝不浪费 PT 额度）
                    if not getattr(media, "tmdb_id", None) and getattr(media, "douban_id", None):
                        resolved_media = self._resolve_douban_to_mediainfo(media)
                        if not resolved_media or not getattr(resolved_media, "tmdb_id", None):
                            trace("豆瓣映射", f"{media.title_year}（豆瓣 {media.douban_id}）：未匹配到 TMDB，跳过（不消耗 PT 额度）")
                            continue
                        media = resolved_media
                    excl_country_after = self._is_excluded_country_movie(media)
                    if excl_country_after:
                        trace("国家排除", f"{media.title_year}：命中排除国家「{excl_country_after}」，自动跳过（不消耗 PT 额度）")
                        continue
                    tmdb_id = str(media.tmdb_id)
                    if library_snapshot and tmdb_id in (library_snapshot.get("tmdb_ids") or set()):
                        try:
                            self._get_catalog_db().mark_in_emby(
                                douban_id=getattr(media, "douban_id", None),
                                tmdb_id=int(media.tmdb_id),
                                in_emby=1,
                            )
                        except Exception:
                            pass
                        stats["library"] += 1
                        continue
                    if tmdb_id in active_mp_ids:
                        with self._queue_lock:
                            self._remove_queued_movie(tmdb_id, "MoviePilot 已在下载")
                        trace("下载跳过", f"{media.title_year}：MoviePilot 已在下载")
                        continue
                    if tmdb_id in queued_ids:
                        trace("下载跳过", f"{media.title_year}：已在等候下载队列中")
                        continue
                    if self._is_item_subscribed(
                        {
                            "tmdb_id": tmdb_id,
                            "douban_id": str(getattr(media, "douban_id", "") or ""),
                            "title": str(getattr(media, "title", "") or getattr(media, "title_year", "") or ""),
                            "year": str(getattr(media, "year", "") or getattr(media, "release_date", "") or "")[:4],
                        },
                        sub_tmdb_ids,
                        sub_douban_ids,
                        sub_title_years,
                    ):
                        trace("订阅跳过", f"{media.title_year}：已在 MoviePilot 订阅列表中，跳过搜索（不消耗 PT 额度）")
                        continue
                    if tmdb_id in pushed_ids:
                        stats["pushed"] += 1
                        continue
                    if tmdb_id in suppressed_ids:
                        stats["suppressed"] += 1
                        continue
                    if tmdb_id in no_resource_ids:
                        stats["cached"] += 1
                        continue
                    if tmdb_id in attempted:
                        continue
                    attempted.add(tmdb_id)
                    cached = scan_cache.get(tmdb_id)
                    if cached and cached.get("status") == "library":
                        if not library_snapshot or not self._snapshot_has_movie(library_snapshot, media):
                            scan_cache.pop(tmdb_id, None)  # Emby 移除或索引不可用时重新核验。
                            scan_history.pop(tmdb_id, None)
                            cached = None
                    if cached and cached.get("status") in {"library", "no_resource", "error"}:
                        stats["cached"] += 1
                        continue
                    if stats["searched"] >= self._max_searches:
                        break
                    try:
                        if (self._snapshot_has_movie(library_snapshot, media)
                                if library_snapshot else self._already_in_library(media)):
                            stats["library"] += 1
                            scan_cache[tmdb_id] = {
                                "status": "library", "checked_at": datetime.now().isoformat(timespec="seconds")}
                            continue
                        stats["searched"] += 1
                        bucket_searched += 1
                        self._set_run_status(run_id, source, "搜索站点", f"正在查询 {media.title_year}", target=target, selected=len(selected), searched=stats["searched"], sent=stream_sent)
                        trace("资源查询", f"第 {stats['searched']}/{self._max_searches} 部：{media.title_year}，开始搜索站点 {self._site_ids}")
                        outcome = self._search_with_policy(media, purpose="random")
                        if not outcome.contexts:
                            stats["no_resource"] += 1
                            miss = self._record_search_miss(
                                media, "random", outcome.kind or miss_policy.NO_RELEASE, outcome.detail)
                            trace("资源查询",
                                  f"{media.title_year}：{outcome.detail or '未匹配到资源'}"
                                  f"（冷却 {miss_policy.ttl(outcome.kind or miss_policy.NO_RELEASE, miss['age_days'], miss['misses'])}）")
                            # 只在扫描缓存里保留短标记，不再写入永久名单；
                            # 真正的冷却由 _load_no_resource 依据类型与过期时间判断。
                            scan_cache[tmdb_id] = {
                                "status": "no_resource", "scope": search_scope,
                                "age_days": miss["age_days"], "resource_misses": miss["misses"],
                                "checked_at": miss["checked_at"]}
                            no_resource_ids.add(tmdb_id)
                            continue
                        best = outcome.contexts[0]
                        if not stream_auto:
                            selected.append((media, best))
                        scan_history.pop(tmdb_id, None)
                        self._clear_search_miss(tmdb_id)
                        torrent = best.torrent_info
                        trace("筛选成功", f"{media.title_year}：{torrent.title or '未知资源'}；站点 {torrent.site}；大小 {StringUtils.format_size(torrent.size) if torrent.size else '未知'}")
                        if stream_auto:
                            # 提交前再做一次轻量入库核验，避免扫描期间恰好入库造成重复下载。
                            if self._already_in_library(media):
                                trace("发送跳过", f"{media.title_year}：提交前复核发现已在媒体库")
                                scan_cache[tmdb_id] = {
                                    "status": "library", "checked_at": datetime.now().isoformat(timespec="seconds")}
                            else:
                                handled, submitted = self._auto_download_movie(
                                    media, best,
                                    force_queue=stream_submitted >= stream_slots,
                                    allow_queue=True,
                                    source="random",
                                    alternatives=outcome.contexts[1:5],
                                )
                                if handled:
                                    selected.append((media, best))
                                    stream_handled_ids.add(tmdb_id)
                                    if submitted:
                                        stream_submitted += 1
                                    pushed_ids.add(tmdb_id)
                                    pushed[tmdb_id] = datetime.now().isoformat(timespec="seconds")
                                    self.save_data(self._pushed_key, pushed)
                                    stream_sent += 1
                                    trace(
                                        "推送成功",
                                        f"{media.title_year}：{'已立即提交下载' if submitted else '已加入等候下载'}；"
                                        f"本轮累计 {stream_sent}/{target}",
                                    )
                                    self._set_run_status(
                                        run_id, source, "命中即提交", f"刚处理 {media.title_year}",
                                        target=target, selected=len(selected),
                                        searched=stats["searched"], sent=stream_sent,
                                    )
                        self._set_run_status(run_id, source, "搜索站点", f"已选中 {media.title_year}", target=target, selected=len(selected), searched=stats["searched"], sent=stream_sent)
                        if not stream_auto or tmdb_id in stream_handled_ids:
                            bucket_sent += 1
                    except PTSearchUnavailable as err:
                        site_unavailable = True
                        stats["errors"] += 1
                        trace("筛选异常", f"站点暂不可用，本轮停止继续搜索：{err}", "warning")
                        break
                    except Exception as err:
                        stats["errors"] += 1
                        trace("筛选异常", f"{media.title_year}：{err}", "error")
                        scan_cache[tmdb_id] = {
                            "status": "error", "scope": search_scope,
                            "checked_at": datetime.now().isoformat(timespec="seconds")}
                        logger.error(f"电影推送处理 {media.title_year} 失败：{err}", exc_info=True)
                return bucket_sent

            for bucket_name, wanted in plans:
                if site_unavailable or scan_time_exhausted:
                    break
                try_bucket(buckets[bucket_name], wanted)

            # 某一组资源不足时，按新片→近期→经典→随机的顺序继续补齐到总数。
            if (stream_sent if stream_auto else len(selected)) < target and not month_task and not site_unavailable and not scan_time_exhausted:
                fallback = []
                for bucket_name in ("new", "recent", "classic", "random"):
                    fallback.extend(buckets[bucket_name])
                try_bucket(fallback, target - (stream_sent if stream_auto else len(selected)))

            # 扫描阶段完成后才集中发送，避免用户在漫长搜索过程中零散收到消息。
            diagnostic = (
                f"TMDB候选 {stats['tmdb']}，已推送跳过 {stats['pushed']}，不再推送 {stats['suppressed']}，"
                f"缓存跳过 {stats['cached']}，媒体库已有 {stats['library']}，查询站点 {stats['searched']}，"
                f"无资源/未命中过滤 {stats['no_resource']}，异常 {stats['errors']}，选中 {len(selected)}"
            )
            logger.info(f"电影扫描完成：{diagnostic}；开始集中推送")
            trace("扫描完成", diagnostic)
            trace("候选名单", "、".join(media.title_year for media, _ in selected) or "无")
            if auto_mode and selected:
                library_snapshot = self._library_snapshot_for_scan(force=True)
                if not library_snapshot:
                    trace("运行终止", "提交前未能复核 Emby 目录，未新增下载或等候任务", "warning")
                    return
            self._set_run_status(run_id, source, "批量发送", diagnostic, target=target, selected=len(selected), searched=stats["searched"], sent=stream_sent)
            if self._disk_guard_blocks_new():
                trace("运行终止", "扫描结束时触发硬盘保护；没有发送或新增下载", "warning")
                self._set_run_status(run_id, source, "已终止", "硬盘空间保护中", target=target, selected=len(selected), searched=stats["searched"], sent=0)
                logger.warning("扫描完成时硬盘保护已启动，本轮候选保留在扫描缓存但不推送、不下载")
                scan_history.update(scan_cache)
                self.save_data(self._scan_cache_key, scan_history)
                return
            sent = stream_sent

            def send_batch(auto_slots: int = 0, allow_queue: bool = True) -> None:
                nonlocal sent
                auto_submitted = 0
                for media, best in selected:
                    if month_task_id and not (self._monthly_task(month_task_id) or {}).get("active"):
                        break
                    if self._disk_guard_blocks_new():
                        logger.warning("批量推送期间触发硬盘保护，剩余电影停止推送和下载")
                        break
                    tmdb_id = str(media.tmdb_id)
                    if tmdb_id in stream_handled_ids:
                        continue
                    try:
                        # 快照获取后电影可能刚入库；真正下载前仅对选中的少数影片再核验一次。
                        if ((library_snapshot and self._snapshot_has_movie(library_snapshot, media))
                                or self._already_in_library(media)):
                            trace("发送跳过", f"{media.title_year}：提交前复核发现已在媒体库")
                            scan_cache[tmdb_id] = {
                                "status": "library", "checked_at": datetime.now().isoformat(timespec="seconds")}
                            continue
                        # 手动“立即运行”与定时开关相互独立，但执行与定时任务
                        # 完全相同：自动下载模式下真实提交下载；达到并发上限
                        # 或触发硬盘保护时进入等候队列。
                        if auto_mode:
                            # 手动立即运行是一次有严格数量上限的实际测试。
                            # 没有空位的项目不能进入长期队列，否则用户只点一次
                            # “运行 5 部”，后续却会随着空位不断继续下载。
                            if not allow_queue and auto_submitted >= auto_slots:
                                break
                            handled, submitted = self._auto_download_movie(
                                media, best,
                                force_queue=allow_queue and auto_submitted >= auto_slots,
                                allow_queue=allow_queue,
                                source="annual" if month_task else "random",
                            )
                            if not handled:
                                trace("提交失败", f"{media.title_year}：未提交，也未加入本次发送", "warning")
                                continue
                            if submitted:
                                auto_submitted += 1
                        else:
                            self._push_movie(media, best)
                        pushed_ids.add(tmdb_id)
                        pushed[tmdb_id] = datetime.now().isoformat(timespec="seconds")
                        sent += 1
                        trace("推送成功", f"{media.title_year}：{'已提交下载' if auto_mode and submitted else '已加入等候下载' if auto_mode else '已发送手动确认消息'}")
                        self._set_run_status(run_id, source, "批量发送", f"刚发送 {media.title_year}", target=target, selected=len(selected), searched=stats["searched"], sent=sent)
                    except Exception as err:
                        trace("推送失败", f"{media.title_year}：{err}", "error")
                        logger.error(f"集中推送 {media.title_year} 失败：{err}", exc_info=True)

            if auto_mode:
                # 锁住“读随机电影活动数→批量提交”全过程；年度任务有独立名额。
                with self._queue_lock:
                    _, active = self._active_download_counts()
                    slots = max(0, self._max_active_downloads - active)
                    send_batch(slots, allow_queue=not test_mode)
                if test_mode and len(selected) > sent:
                    skipped = len(selected) - sent
                    if slots <= 0:
                        notice = (
                            f"正在下载任务已满：{active}/{self._max_active_downloads}。\n"
                            f"本次立即运行未提交电影，选中的 {len(selected)} 部没有加入等候队列。"
                        )
                        title = "❌ 电影推荐立即运行失败"
                    else:
                        notice = (
                            f"立即运行目标 {target} 部，当前已有 {active}/{self._max_active_downloads} 部正在下载。\n"
                            f"本次实际提交 {sent} 部；受同时下载上限限制，另外 {skipped} 部没有加入等候队列。"
                        )
                        title = "⚠️ 电影推荐立即运行受限"
                    source, result = self._send_telegram_direct(
                        title=title,
                        text=notice,
                        userid=self._telegram_target(),
                        disable_web_page_preview=True,
                    )
                    if not source or not result:
                        self._report_error("Telegram", "立即运行受限通知未送达 Telegram，请检查机器人和目标频道权限", notify=False)
                    logger.warning(notice.replace("\n", " "))
            else:
                send_batch()

            scan_history.update(scan_cache)
            self.save_data(self._scan_cache_key, scan_history)
            self.save_data(self._pushed_key, pushed)
            trace("运行完成", f"目标 {target} 部；选中 {len(selected)} 部；推送 {sent} 部；提交下载详见‘提交下载’日志")
            self._set_run_status(run_id, source, "已完成", diagnostic, target=target, selected=len(selected), searched=stats["searched"], sent=sent)
            logger.info(f"智能下载影视资源完成：目标 {target}，实际推送 {sent} 部，手动立即运行={test_mode}")
            if sent == 0 and not month_task and not (auto_mode and test_mode and selected):
                _, result = self._send_telegram_direct(
                    title="智能电影推荐立即运行完成",
                    text=f"本轮未选出电影。\n{diagnostic}",
                    userid=self._telegram_target(),
                )
                if not result:
                    trace("通知失败", "无候选结果的 Telegram 通知未送达", "warning")
                    self._report_error("Telegram", "本轮未选出电影的通知未送达 Telegram", notify=False)
        except Exception as err:
            trace("运行异常", f"{type(err).__name__}：{err}", "error")
            self._set_run_status(run_id, source, "运行失败", str(err)[:300])
            logger.error(f"电影推荐运行失败：{err}", exc_info=True)
        finally:
            if month_task_id and self._monthly_task(month_task_id):
                self._update_monthly_task(
                    month_task_id,
                    last_run_at=datetime.now(tz=pytz.timezone(settings.TZ)).isoformat(timespec="seconds"),
                )
            self._round_pt_budget = None
            self._running_lock.release()

    @eventmanager.register(EventType.MessageAction)
    def message_action(self, event: Event):
        data = event.event_data or {}
        if data.get("plugin_id") != self.__class__.__name__:
            return
        callback = str(data.get("text") or "")
        if "|" not in callback:
            return
        action, key = callback.split("|", 1)
        if action not in {"download", "suppress", "disk_ack", "stats", "control"}:
            return
        channel = data.get("channel")
        source = data.get("source")
        userid = data.get("userid")
        username = data.get("username")
        message_id = data.get("original_message_id")
        chat_id = data.get("original_chat_id")

        if not self._is_telegram_admin(userid, username):
            logger.warning(f"拒绝非管理员操作电影推荐：userid={userid}, username={username}, action={action}")
            self._reply_telegram_action("无操作权限", "只有 Telegram 管理员可以操作电影推荐。", chat_id)
            return
        if action == "control":
            if source and message_id:
                self._delete_telegram_message(source, message_id, chat_id)
            if key == "status":
                self._show_telegram_status(str(chat_id or userid or ""), userid, username)
            elif key == "disk":
                self._show_telegram_disk(str(chat_id or userid or ""), userid, username)
            else:
                result = self._telegram_control_action(key)
                self._reply_telegram_action("任务控制", result, chat_id)
                self._show_telegram_controls(str(chat_id or userid or ""), userid, username)
            return
        if action == "stats":
            if key == "controls":
                if source and message_id:
                    self._delete_telegram_message(source, message_id, chat_id)
                self._show_telegram_controls(str(chat_id or userid or ""), userid, username)
                return
            if key == "disk":
                if source and message_id:
                    self._delete_telegram_message(source, message_id, chat_id)
                self._show_telegram_disk(str(chat_id or userid or ""), userid, username)
                return
            messages = self._telegram_stats_messages(key)
            if not messages:
                self._reply_telegram_action("统计失败", "未知统计范围，请重新输入 /smartmovie。", chat_id)
                return
            if source and message_id:
                self._delete_telegram_message(source, message_id, chat_id)
            target = str(chat_id or userid or self._telegram_target() or "")
            for title, body in messages:
                sent_source, result = self._send_telegram_direct(
                    title=title, text=body, userid=target, parse_mode="HTML")
                if not result:
                    self._report_error("Telegram", f"Telegram 统计结果未送达：{key}", notify=False)
                    break
                self._delete_telegram_reply_later(sent_source, result, seconds=600)
            return
        pending = self._load_pending()
        item = pending.get(key)
        if action == "disk_ack":
            result = self._ack_disk_guard(key)
            if result.get("success") and source and message_id:
                self._delete_telegram_message(source, message_id, chat_id)
            self._reply_telegram_action("硬盘保护", result.get("message") or "已处理", chat_id)
            return
        if action == "download" and not self._enabled:
            self._reply_telegram_action("插件已关闭",
                                        "当前不会提交或加入等候下载；请先在插件页面开启“插件状态”。", chat_id)
            return
        if action == "download" and self._disk_guard_blocks_new():
            self._reply_telegram_action("硬盘保护中",
                                        "暂不接受新下载；原推荐保留，清理空间并手动恢复保护后可再点击。", chat_id)
            return
        if not item:
            self._reply_telegram_action("操作失败", "这条推荐已过期，请等待下一轮推荐。", chat_id)
            return

        # 管理员点击即视为确认：先移除任务并立即撤回原消息，不等待后续下载反馈。
        pending.pop(key, None)
        self.save_data(self._pending_key, pending)
        self._remove_daily_record(key)
        if source and message_id:
            deleted = self._delete_telegram_message(source, message_id, chat_id)
            if not deleted:
                logger.warning(f"已接收电影推荐操作，但删除 Telegram 原消息失败：message_id={message_id}")

        if action == "suppress":
            tmdb_id = str(item.get("tmdb_id"))
            suppressed = self._load_suppressed()
            suppressed[tmdb_id] = {
                "title": " ".join(
                    value for value in [str(item.get("title") or "").strip(), str(item.get("year") or "").strip()]
                    if value
                ) or f"TMDB {tmdb_id}",
                "added_at": datetime.now().isoformat(timespec="seconds"),
            }
            self.save_data(self._suppressed_key, suppressed)
            logger.info(f"已加入不再推送列表：{suppressed[tmdb_id]['title']} (TMDB {tmdb_id})")
            return

        results = self._search_site_contexts(int(item["tmdb_id"]))
        context = next(
            (ctx for ctx in results if self._torrent_identity(ctx) == item.get("torrent_identity")),
            results[0] if results else None,
        )
        if not context:
            self._reply_telegram_action("下载失败", "所选站点中已找不到这条资源。", chat_id)
            return

        media = context.media_info
        # 独立机器人按钮不能把 MoviePilot 默认 TG 渠道传给下载链。
        download_channel = None if source == "__custom_telegram__" else channel
        download_userid = None if source == "__custom_telegram__" else userid
        with self._queue_lock:
            _, active = self._active_download_counts()
            if self._disk_guard_blocks_new() or active >= self._max_active_downloads:
                self._enqueue_download(media, context, channel=download_channel,
                                       userid=download_userid)
                logger.info(
                    f"管理员确认后进入等候下载：{media.title_year}，"
                    f"硬盘保护={self._disk_guard_blocks_new()}，活动任务 {active}/{self._max_active_downloads}"
                )
                return

            ok, error = self._submit_download(
                media, context, channel=download_channel, userid=download_userid,
                username="Telegram 智能电影推荐",
            )
        if not ok:
            self._reply_telegram_action("下载提交失败", error or "未知错误", chat_id)
            return


