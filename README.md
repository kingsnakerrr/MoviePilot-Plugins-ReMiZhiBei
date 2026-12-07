# MoviePilot V2 综合插件仓库（惹咪之北）

本仓库整合了 4 个 MoviePilot V2 插件，只需在 MoviePilot 插件市场中添加**这一个仓库地址**，即可搜索、安装并一键升级全部插件。

## 插件市场一键安装

在 MoviePilot V2 **设定 → 系统 → 插件市场仓库**（或 `docker-compose.yml` 环境变量 `PLUGIN_MARKET`）中添加：

```text
https://github.com/kingsnakerrr/MoviePilot-Plugins-ReMiZhiBei/
```

保存并刷新插件市场后，即可直接搜索安装以下任意插件。

---

## 收录插件一览

| 插件名称 | 插件 ID | 当前版本 | 功能简介 | 详细文档与目录 |
| --- | --- | :---: | --- | --- |
| **智能下载电影资源_惹咪之北** | `SmartMoviePush` | `v0.9.109` | 新片 / 近期口碑 / 经典高分 / 全库降序轮转自动推荐与下载；IMDb 优先查站、4 阶段状态统计、自动恢复硬盘保护、Telegram 交互控制 | [查看说明](plugins.v2/smartmoviepush/README.md) · [插件目录](plugins.v2/smartmoviepush/) |
| **智能下载电视剧资源_惹咪之北** | `SmartTVPush` | `v0.3.14` | 电视剧、日韩欧美动漫发现与整季/单集补缺下载；Emby 实时查重、IMDb 优先查站、特典花絮自动兼容、自动恢复硬盘保护 | [查看说明](plugins.v2/smarttvpush/README.md) · [插件目录](plugins.v2/smarttvpush/) |
| **Rclone Manager 控制台** | `RcloneManager` | `v0.3.5` | 在 MoviePilot 内监控独立 `rclone-manager` 容器的实时传输速度与任务状态，支持启停、一键安装与跳转原控制台 | [查看说明](plugins.v2/rclonemanager/README.md) · [插件目录](plugins.v2/rclonemanager/) |
| **Emby 入库通知** | `EmbyNotifier` | `v1.1.0` | 监控独立 `emby-tg-notifier` 服务在线状态、Emby 路由统计与最近 Webhook 记录，并提供一键进入通知控制台入口 | [查看说明](plugins.v2/embynotifier/README.md) · [插件目录](plugins.v2/embynotifier/) |

---

## 目录结构

```text
MoviePilot-Plugins-ReMiZhiBei/
├── README.md                         # 仓库首页与插件导航
├── package.v2.json                   # MoviePilot V2 插件市场统一索引
├── plugins.v2/
│   ├── smartmoviepush/               # 智能下载电影资源_惹咪之北
│   ├── smarttvpush/                  # 智能下载电视剧资源_惹咪之北
│   ├── rclonemanager/                # Rclone Manager 控制台
│   └── embynotifier/                 # Emby 入库通知
└── tests/                            # 各插件回归测试
```

> 说明：各插件目录名严格遵循 MoviePilot V2 规范（与插件类名小写一致），确保插件市场自动识别、安装与在线升级。
