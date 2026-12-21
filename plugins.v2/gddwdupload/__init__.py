import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import uvicorn
from fastapi import Request, Response

from app.log import logger
from app.plugins import _PluginBase


class GdDwdUpload(_PluginBase):
    plugin_name = "DWD群组上传_惹咪之北"
    plugin_desc = "Google Drive 域级委派(DWD)群组上传 + YiYiMedia 原生双通道联动与增量刮削控制台（仅限 MP 插件页免密直达）。"
    plugin_icon = "https://rclone.org/img/rclone-32x32.png"
    plugin_version = "2.0.1"
    plugin_author = "kingsnakerrr"
    author_url = "https://github.com/kingsnakerrr/MoviePilot-Plugins-ReMiZhiBei"
    plugin_config_prefix = "gddwdupload_"
    plugin_order = 20
    auth_level = 1

    _enabled: bool = False
    _web_port: int = 8765
    _web_host: str = ""
    _server: Optional[uvicorn.Server] = None
    _thread: Optional[threading.Thread] = None

    def init_plugin(self, config: dict = None):
        self.stop_service()
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._web_host = str(config.get("web_host") or "").strip().rstrip("/")
        try:
            self._web_port = int(config.get("web_port") or 8765)
        except Exception:
            self._web_port = 8765

        if self._enabled:
            self._start_backend()

    def _data_dir(self) -> str:
        d = os.environ.get("GD_DWD_DATA_DIR") or ("/config/gddwdupload_data" if os.path.isdir("/config") else "/tmp/gddwdupload_data")
        os.makedirs(d, exist_ok=True)
        return d

    def _secret_key(self) -> bytes:
        path = os.path.join(self._data_dir(), ".secret_key")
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

    def _make_sso_ticket(self) -> str:
        payload = {"exp": int(time.time()) + 600, "nonce": secrets.token_hex(8), "src": "mp"}
        raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("utf-8")
        sig = hmac.new(self._secret_key(), ("mp-sso:" + raw).encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{raw}.{sig}"

    def _start_backend(self):
        try:
            os.environ["GD_DWD_DATA_DIR"] = self._data_dir()
            self._secret_key()
            from .web.main import app as web_app
            from .web.runner import start_background_watcher

            start_background_watcher()
            cfg = uvicorn.Config(
                app=web_app,
                host="0.0.0.0",
                port=self._web_port,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(cfg)
            server.install_signal_handlers = lambda: None
            self._server = server
            self._thread = threading.Thread(target=server.run, name="gddwdupload-web", daemon=True)
            self._thread.start()
            logger.info(f"DWD群组上传_惹咪之北 Web 控制台已启动 (端口 {self._web_port}，仅限 MP 插件页免密直达)")
        except Exception as e:
            logger.error(f"DWD群组上传_惹咪之北 启动失败: {e}")

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/ui",
                "endpoint": self._api_ui,
                "methods": ["GET"],
                "allow_anonymous": True,
                "summary": "打开 DWD 群组上传控制台",
            },
            {
                "path": "/api/{subpath:path}",
                "endpoint": self._api_proxy,
                "methods": ["GET", "POST", "PUT", "DELETE"],
                "allow_anonymous": True,
                "summary": "DWD 群组上传控制台 API 代理",
            },
        ]

    async def _api_ui(self, request: Request):
        if not self._enabled:
            return Response(
                content="<h3 style='font-family:sans-serif;padding:24px;background:#0f172a;color:#e2e8f0;'>请先在 MoviePilot 插件设置中启用「DWD群组上传_惹咪之北」</h3>",
                media_type="text/html; charset=utf-8",
                status_code=503,
            )
        qs = request.url.query
        url = f"http://127.0.0.1:{self._web_port}/" + (f"?{qs}" if qs else "")
        fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length", "connection")}
        fwd_headers["X-GDDWD-Base"] = "/api/v1/plugin/GdDwdUpload"
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            upstream = await client.get(url, headers=fwd_headers)
        resp = Response(content=upstream.content, status_code=upstream.status_code)
        for k, v in upstream.headers.multi_items():
            lk = k.lower()
            if lk in ("content-length", "transfer-encoding", "connection", "content-encoding"):
                continue
            if lk == "location" and v == "/":
                v = "/api/v1/plugin/GdDwdUpload/ui"
            resp.headers.append(k, v)
        return resp

    async def _api_proxy(self, subpath: str, request: Request):
        if not self._enabled:
            return Response(content='{"detail":"插件未启用"}', media_type="application/json", status_code=503)
        qs = request.url.query
        url = f"http://127.0.0.1:{self._web_port}/api/{subpath}" + (f"?{qs}" if qs else "")
        body = await request.body()
        fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length", "connection")}
        fwd_headers["X-GDDWD-Base"] = "/api/v1/plugin/GdDwdUpload"
        async with httpx.AsyncClient(timeout=180.0, follow_redirects=False) as client:
            upstream = await client.request(
                method=request.method,
                url=url,
                headers=fwd_headers,
                content=body,
            )
        resp = Response(content=upstream.content, status_code=upstream.status_code)
        for k, v in upstream.headers.multi_items():
            lk = k.lower()
            if lk in ("content-length", "transfer-encoding", "connection", "content-encoding"):
                continue
            resp.headers.append(k, v)
        return resp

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
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "web_port",
                                            "label": "控制台端口",
                                            "type": "number",
                                            "placeholder": "8765",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "web_host",
                                            "label": "可选：直连主机 IP/域名（留空默认走 MP 代理）",
                                            "placeholder": "例如 144.225.43.30",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "安全策略：无需密码，仅支持从本插件页面点击按钮免密直达；直接访问端口或其他来源将被拒绝（403）。数据保存在 /config/gddwdupload_data。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "web_port": 8765,
            "web_host": "",
        }

    def get_page(self) -> List[dict]:
        is_alive = bool(self._thread and self._thread.is_alive())
        ticket = self._make_sso_ticket() if self._enabled else ""
        proxy_url = f"/api/v1/plugin/GdDwdUpload/ui?sso={ticket}" if ticket else "#"
        buttons = []
        if self._enabled and is_alive and self._web_host:
            host_clean = self._web_host.replace("http://", "").replace("https://", "")
            direct_url = f"http://{host_clean}:{self._web_port}/?sso={ticket}"
            buttons.append(
                {
                    "component": "VBtn",
                    "props": {
                        "color": "primary",
                        "href": direct_url,
                        "target": "_blank",
                        "prepend-icon": "mdi-open-in-new",
                        "class": "mr-3",
                    },
                    "text": f"打开独立控制台（:{self._web_port} 端口，无密码免密直达）",
                }
            )
        buttons.append(
            {
                "component": "VBtn",
                "props": {
                    "color": "secondary" if (self._enabled and is_alive and self._web_host) else "primary",
                    "variant": "tonal" if (self._enabled and is_alive and self._web_host) else "flat",
                    "href": proxy_url,
                    "target": "_blank",
                    "disabled": not (self._enabled and is_alive),
                    "prepend-icon": "mdi-web",
                },
                "text": "备用入口（MP 代理免密）" if (self._enabled and is_alive and self._web_host) else "打开 DWD 群组上传控制台（免密直达）",
            }
        )

        return [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "pa-4"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "text": f"🚀 DWD 群组上传_惹咪之北（v{self.plugin_version}）",
                    },
                    {
                        "component": "VCardSubtitle",
                        "text": (
                            f"控制台运行中（端口 :{self._web_port}）· 仅限通过本页面免密访问，直接外部访问已拒绝"
                            if (self._enabled and is_alive)
                            else "插件未启用，请点右上角设置开启「启用插件」"
                        ),
                    },
                    {
                        "component": "VCardText",
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 mb-4"},
                                "text": "纯净重构版：彻底移除普通 SA 池与零散补丁，专注 Google Workspace 域级委派(DWD)多成员轮换上传 + YiYiMedia 原生上传池状态联动与自动增量刮削。",
                            },
                            {
                                "component": "div",
                                "props": {"class": "d-flex flex-wrap align-center"},
                                "content": buttons,
                            },
                        ],
                    },
                ],
            }
        ]

    def stop_service(self):
        try:
            from .web.runner import stop_background_watcher
            stop_background_watcher()
        except Exception:
            pass
        if self._server:
            try:
                self._server.should_exit = True
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            try:
                self._thread.join(timeout=3)
            except Exception:
                pass
        self._server = None
        self._thread = None
