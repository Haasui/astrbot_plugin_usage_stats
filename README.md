# 用量统计

按插件、模型和提供方查看 AstrBot 的文本模型调用、Token 用量和估算费用。可以从一根趋势柱查到当时的请求，也可以选一条消息，比较各来源用了多少 Token、占了多少费用。

**首次安装默认不采集。** 本文档对应 `1.3.1`。插件市场、[主分支](<https://github.com/Haasui/astrbot_plugin_usage_stats>)和 [GitHub Releases](<https://github.com/Haasui/astrbot_plugin_usage_stats/releases>) 的版本可能不同，请以实际安装的版本为准。

## 安装或升级

**从 1.0.1 等旧版升级前，先正常停止 AstrBot，备份整个插件数据目录和插件配置。** 新版会升级明细库，旧版不能直接读取升级后的数据库。如需降级，请同时恢复旧插件和同一批备份。详见[备份与重置](<docs/USAGE.md#备份与重置>)。

已安装 1.3.0 且页面反复报「读取失败」时，请更新到 1.3.1，正常重启 AstrBot 后重新打开页面。无需重置统计。

在 AstrBot 插件管理中搜索「用量统计」，或使用仓库地址 `https://github.com/Haasui/astrbot_plugin_usage_stats` 安装。也可以上传安装包。安装或更新后重载插件，确认版本号。

最低声明版本为 AstrBot 4.11.0。页面、配置保存和宿主对账各自依赖 AstrBot 提供的接口，详见[兼容性与启用步骤](<docs/USAGE.md#安装与启用>)。

## 记录第一笔调用

1. 打开 **用量统计 → 管理 → 数据管理**，勾选 **启用用量采集**。
2. 要按消息查看任务或查单笔请求，再勾选 **保存调用明细**。点击 **保存设置**。明细只从开启后记录。
3. 发起一次新的文本模型对话，刷新 **总览**。管理员也可以发 `/usage day` 查看今天的用量。
4. 如果有 Token 但没有费用，到 **管理 → 价格统计** 核对模型名与单价。可以手动填价，也可以点击 **更新参考价** 获取 Models.dev 目录。

## 从哪里查

| 入口 | 可以做什么 |
| --- | --- |
| [总览](<docs/USAGE.md#看总览与趋势>) | 切换费用和 Token，查看来源占比、预算进度和高费用任务。 |
| [用量分析](<docs/USAGE.md#查看排行与线路>) | 按插件、模型或提供方排行，比较缓存效益和线路成本。 |
| [任务与请求](<docs/USAGE.md#单次任务>) | 对比一条消息的费用和 Token 构成，打开[请求明细与导出](<docs/USAGE.md#查看请求明细与导出>)或查看独立调用日志。 |
| [运行诊断](<docs/USAGE.md#使用运行分析>) | [核对 AstrBot 首页的 Token](<docs/USAGE.md#核对同一时段的-token>)，查异常消耗、运行与交付、分流模拟、逐日档案、变更簿和模型实验。 |
| [管理](<docs/CONFIGURATION.md#可在页面保存的设置>) | 设置采集、保留期限、[价格](<docs/USAGE.md#配置估算价格>)和[预算](<docs/USAGE.md#预算预警>)，按需查询[供应商余额](<docs/USAGE.md#供应商余额>)。 |

## 数字和隐私

- 统计范围是当前进程中经过 AstrBot 文本模型接口的调用。直接使用第三方 SDK、独立图片生成或其他进程的消耗可能不在其中。
- 费用按当前价表估算，缺价或未上报用量不等于免费。预算只提醒，不会停止调用。实际扣费以供应商账单为准。
- 结构化明细不保存消息正文、会话标识或密钥。可选的文本日志和调试日志含会话标识，分享前请脱敏。
- 宿主跟踪读取、余额查询和模型实验默认关闭。真实模型实验需要管理员预览并确认，可能产生费用。

[使用指南](<docs/USAGE.md>) · [管理员指令](<docs/USAGE.md#聊天指令>) · [配置参考](<docs/CONFIGURATION.md>) · [统计口径](<docs/ARCHITECTURE.md#统计口径>) · [更新记录](<CHANGELOG.md>) · [开发与贡献](<https://github.com/Haasui/astrbot_plugin_usage_stats/blob/main/docs/DEVELOPMENT.md>)

## 许可与来源

本项目采用 [AGPL-3.0](<LICENSE>)。统计页设计参考 EasyCLIProxyAPI，公共参考价格来自 Models.dev。来源与第三方许可见[第三方声明](<THIRD_PARTY_NOTICES.md>)。
