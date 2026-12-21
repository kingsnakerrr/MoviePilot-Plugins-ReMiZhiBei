# MoviePilot-Plugins-ReMiZhiBei（惹咪之北 MoviePilot 插件合集）

本仓库收录 **惹咪之北** 自研与深度优化的 MoviePilot v2/v3 插件合集。**所有插件均内置 GitHub 一键检查与更新功能**（点击插件界面版本号或更新按钮即可一键拉取最新版，同时完全兼容 MoviePilot 插件市场在线更新）。

---

## 插件目录与简介

| 插件名称 | 插件 ID | 当前版本 | 简介与核心作用 | 详细文档 |
| --- | --- | --- | --- | --- |
| **🚀 DWD 群组上传_惹咪之北** | `GdDwdUpload` | `v2.0.0` | **Google Drive 域级委派（DWD）多成员轮换上传 + YiYiMedia 双通道联动**。突破普通 SA 约 2.5TB/日瓶颈，支持两级并发控制（全局默认 5 任务 + 单任务多文件并发）、上传后 MD5 核验、自动触发 YiYiMedia 增量刮削、仅限 MP 插件页免密直达（拒绝外部直连）与一键更新。 | [查看说明](./plugins.v2/gddwdupload/README.md) |
| **🎬 智能下载电影资源_惹咪之北** | `SmartMoviePush` | `v1.2.23` | **豆瓣本地电影片库 + 年度榜单 + 全自动 PT 高分电影下载**。精简 4 标签布局（随机下载 / 电影片库 / 年度榜单 / Telegram 设置），支持海报墙实时状态角标（已入库/下载中/排队中/无资源）、年度榜单地区/类型/排除地区筛选、馒头自适应防限流、硬盘保护与一键更新。 | [查看说明](./plugins.v2/smartmoviepush/README.md) |
| **📺 智能下载电视剧资源_惹咪之北** | `SmartTVPush` | `v0.3.15` | **剧集与动漫智能选片下载与缺集补全**。独立于电影插件，支持完整季度核验、缺集扫描、动漫目录浏览、硬盘空间保护、专属 Telegram 按钮联动与一键更新。 | [查看说明](./plugins.v2/smarttvpush/README.md) |
| **☁️ Rclone Manager 控制台** | `RcloneManager` | `v0.3.6` | **MoviePilot 内嵌 Rclone Manager 监控与启停控制台**。实时查看上传队列、传输速率与进度条，一键启停服务与跳转原管理界面，内置一键更新。 | [查看说明](./plugins.v2/rclonemanager/README.md) |
| **🔔 Emby 入库通知** | `EmbyNotifier` | `v1.1.1` | **Emby / YiYiMedia 入库 Webhook 通知联动面板**。在 MP 内实时查看通知服务状态、已启用媒体库任务与最近 Webhook 记录，内置一键更新。 | [查看说明](./plugins.v2/embynotifier/README.md) |
| **🧪 智能下载电影资源_惹咪之北_测试** | `SmartMoviePushTest` | `v1.2.23` | `SmartMoviePush` 的并行测试分支（与正式版保持同步），用于新功能灰度验证。 | [查看说明](./plugins.v2/smartmoviepushtest/README.md) |

---

## 安装与更新方式

### 1. 在 MoviePilot 插件市场添加本仓库
在 MoviePilot **设置 → 插件 → 插件市场仓库** 中添加：
```text
https://github.com/kingsnakerrr/MoviePilot-Plugins-ReMiZhiBei
```
保存后即可在插件市场直接搜索并安装上述所有插件。

### 2. 一键更新（全插件通用）
- **方式一（插件内一键更新）**：打开任意插件页面，点击顶部版本号（或「一键更新到 GitHub 最新版」按钮），自动检查 `package.v2.json` 并一键拉取覆盖最新代码，随后重启 MoviePilot 即可生效（数据持久化在 `/config/`，升级绝不丢失）。
- **方式二（插件市场更新）**：在 MoviePilot 插件市场直接点击对应插件的升级按钮。
