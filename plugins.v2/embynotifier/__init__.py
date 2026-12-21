from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from app.plugins import _PluginBase


def _normalize_http_url(value: Any) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return raw
    return ""


class EmbyNotifier(_PluginBase):
    plugin_name = "Emby 入库通知"
    plugin_desc = "查看独立 Emby Telegram 通知服务状态、任务统计，并一键进入管理控制台。"
    plugin_version = "1.1.1"
    plugin_author = "kingsnakerrr"
    author_url = "https://github.com/kingsnakerrr/MoviePilot-EmbyNotifier"
    plugin_config_prefix = "embynotifier_"
    plugin_order = 30
    auth_level = 1

    _enabled: bool = True
    _console_url: str = ""
    _internal_url: str = "http://127.0.0.1:8787"
    _db_path: str = "/emby-notifier-data/app.db"

    def init_plugin(self, config: dict = None):
        config = config or {}
        self._enabled = bool(config.get("enabled", True))
        self._console_url = _normalize_http_url(config.get("console_url"))
        internal = _normalize_http_url(config.get("internal_url"))
        self._internal_url = internal or "http://127.0.0.1:8787"
        db_path = str(config.get("db_path") or "").strip()
        self._db_path = db_path or "/emby-notifier-data/app.db"

    def get_state(self) -> bool:
        return self._enabled

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [{
            "component": "VForm",
            "content": [{"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                    {"component": "VSwitch", "props": {
                        "model": "enabled",
                        "label": "启用插件",
                    }},
                ]},
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "console_url",
                        "label": "通知控制台外网/浏览器地址",
                        "placeholder": "http://你的服务器IP或域名:8787",
                        "hint": "点击“打开 Emby 通知控制台”按钮跳转的地址（须以 http:// 或 https:// 开头）",
                        "persistent-hint": True,
                    }},
                ]},
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "internal_url",
                        "label": "服务健康检查地址（可选）",
                        "placeholder": "http://127.0.0.1:8787",
                        "hint": "MoviePilot 容器内探测 emby-tg-notifier 是否在线的地址，同机默认 127.0.0.1:8787",
                        "persistent-hint": True,
                    }},
                ]},
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "db_path",
                        "label": "通知数据库路径（可选）",
                        "placeholder": "/emby-notifier-data/app.db",
                        "hint": "挂载到 MoviePilot 容器内的 emby-tg-notifier SQLite 数据库路径（只读读取）",
                        "persistent-hint": True,
                    }},
                ]},
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                     "text": "通知核心运行在独立 Docker 容器中；本插件只负责状态监控与控制台跳转，MoviePilot 升级不会影响通知数据库。"},
                ]},
            ]}],
        }], {
            "enabled": self._enabled,
            "console_url": self._console_url,
            "internal_url": self._internal_url,
            "db_path": self._db_path,
        }

    def _probe_target(self) -> str:
        return self._internal_url or self._console_url or "http://127.0.0.1:8787"

    def _service_online(self) -> tuple[bool, str]:
        target = self._probe_target().rstrip("/") + "/"
        parsed = urlsplit(target)
        is_local = (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
        opener = build_opener(ProxyHandler({})) if is_local else build_opener()
        try:
            request = Request(target, method="GET")
            with opener.open(request, timeout=4) as response:
                return response.status in (200, 301, 302, 303, 307, 308), f"HTTP {response.status}"
        except HTTPError as error:
            if error.code in (200, 301, 302, 303, 307, 308, 401, 403):
                return True, f"HTTP {error.code}"
            return False, f"HTTP {error.code}"
        except (OSError, URLError) as error:
            reason = getattr(error, "reason", None) or error
            return False, f"{type(reason).__name__}: {reason}"

    def _summary(self) -> dict:
        result = {
            "servers": 0,
            "routes": 0,
            "enabled": 0,
            "disabled": 0,
            "last_webhook": "",
            "error": "",
        }
        db_file = Path(self._db_path)
        if not db_file.exists():
            result["error"] = f"未找到通知数据库文件：{db_file}（请确认容器已挂载数据目录）"
            return result
        try:
            with closing(sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=3)) as connection:
                result["servers"] = connection.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
                result["routes"] = connection.execute("SELECT COUNT(*) FROM routes").fetchone()[0]
                result["enabled"] = connection.execute("SELECT COUNT(*) FROM routes WHERE enabled=1").fetchone()[0]
                result["disabled"] = result["routes"] - result["enabled"]
                try:
                    row = connection.execute(
                        "SELECT received_at, event, telegram_count FROM webhook_status ORDER BY received_at DESC LIMIT 1"
                    ).fetchone()
                    if row and row[0]:
                        result["last_webhook"] = f"{row[0]} · {row[1] or '-'}（推送 {row[2] or 0} 条）"
                except sqlite3.Error:
                    pass
        except Exception as error:
            result["error"] = f"{type(error).__name__}: {error}"
        return result

    def get_page(self) -> List[dict]:
        online, detail = self._service_online()
        summary = self._summary()
        cards = [
            ("服务状态", f"运行中（{detail}）" if online else "未连接", "success" if online else "error"),
            ("Emby 服务器", str(summary["servers"]), "primary"),
            ("已启用任务", str(summary["enabled"]), "success"),
            ("已停用任务", str(summary["disabled"]), "warning"),
        ]
        action_children: List[dict] = [
            {"component": "div", "props": {"class": "mb-3"},
             "text": "媒体库任务的启用、停用、频道和 Bot 设置仍在独立控制台完成。切换期间请避免新旧两端同时启用同一个媒体库。"},
        ]
        if summary["last_webhook"]:
            action_children.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis mb-3"},
                "text": f"最近一次 Webhook：{summary['last_webhook']}",
            })
        if self._console_url:
            action_children.append({
                "component": "VBtn",
                "props": {
                    "href": self._console_url,
                    "target": "_blank",
                    "color": "primary",
                    "prepend-icon": "mdi-open-in-new",
                },
                "text": "打开 Emby 通知控制台",
            })
        else:
            action_children.append({
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal"},
                "text": "尚未配置通知控制台地址，请先在插件配置中填写“通知控制台外网/浏览器地址”。",
            })

        return [{"component": "div", "content": [
            {"component": "VAlert", "props": {
                "type": "success" if online else "error",
                "variant": "tonal",
                "class": "mb-4",
            }, "text": ("独立 Emby 通知服务运行正常。" if online else f"通知服务无法访问：{detail}")},
            {"component": "VRow", "props": {"class": "mb-3"}, "content": [
                {"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 3}, "content": [
                    {"component": "VCard", "props": {"variant": "tonal", "color": color}, "content": [
                        {"component": "VCardSubtitle", "text": label},
                        {"component": "VCardTitle", "text": value},
                    ]},
                ]} for label, value, color in cards
            ]},
            {"component": "VCard", "props": {"variant": "outlined", "class": "mb-3"}, "content": [
                {"component": "VCardTitle", "text": f"版本与更新（当前 v{self.plugin_version}）"},
                {"component": "VCardText", "content": [
                    {"component": "div", "props": {"class": "text-caption text-medium-emphasis mb-2"},
                     "text": "支持通过 MoviePilot 插件市场一键更新，或点击下方按钮直接从 GitHub 拉取最新版代码（更新后重启 MoviePilot 生效）。"},
                    {"component": "VBtn", "props": {"color": "info", "variant": "tonal", "prepend-icon": "mdi-cloud-download"},
                     "events": {"click": {"api": "plugin/EmbyNotifier/update/apply", "method": "POST"}},
                     "text": "一键更新到 GitHub 最新版"},
                ]},
            ]},
            {"component": "VCard", "props": {"variant": "outlined"}, "content": [
                {"component": "VCardTitle", "text": "管理入口"},
                {"component": "VCardText", "content": action_children},
            ]},
            *([{"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "class": "mt-3"},
                "text": f"无法读取通知数据库：{summary['error']}"}] if summary["error"] else []),
        ]}]

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/update/check", "endpoint": self._api_update_check, "methods": ["GET", "POST"], "auth": "bear", "summary": "检查 GitHub 更新"},
            {"path": "/update/apply", "endpoint": self._api_update_apply, "methods": ["POST"], "auth": "bear", "summary": "一键更新到 GitHub 最新版"},
        ]

    def _api_update_check(self) -> dict:
        from .self_updater import check_github_update
        try:
            return {"success": True, "data": check_github_update("EmbyNotifier", self.plugin_version)}
        except Exception as e:
            return {"success": False, "message": f"检查更新失败：{e}"}

    def _api_update_apply(self) -> dict:
        from .self_updater import apply_github_update
        import os
        try:
            res = apply_github_update("embynotifier", os.path.dirname(os.path.abspath(__file__)))
            return {"success": True, **res}
        except Exception as e:
            return {"success": False, "message": f"更新失败：{e}"}

    def get_service(self) -> List[Dict[str, Any]]:
        return []

    def stop_service(self):
        pass
