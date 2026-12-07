# Emby 入库通知 MoviePilot 管理插件

MoviePilot V2 插件，用于监控同机或远程独立运行的 `emby-tg-notifier` 服务状态、Emby 服务器与通知路由统计、最近一次 Webhook 记录，并提供一键进入独立控制台的入口。

## 特性

- 支持自定义控制台跳转地址、内部健康检查地址和只读 SQLite 数据库路径，无硬编码主机名，适合多台服务器直接安装使用。
- 本机健康检查自动绕过全局代理，兼容 302/303 登录跳转与 401/403 鉴权响应。
- 只读安全读取 `app.db`，自动释放数据库连接并展示最近一次 Webhook 推送状态。

## 通过 MoviePilot 插件市场安装

在 MoviePilot V2 **设定 → 系统 → 插件市场仓库**（或环境变量 `PLUGIN_MARKET`）中添加本仓库地址：

```text
https://github.com/kingsnakerrr/MoviePilot-EmbyNotifier/
```

保存后在插件市场搜索 **Emby 入库通知** 即可一键安装与升级。
