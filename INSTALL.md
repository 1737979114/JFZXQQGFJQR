# 积分中心 · 安装说明

## 1. 安装（二选一）

- **方式 A（推荐）**：AstrBot 后台 →「插件」→「从本地上传 / 安装插件」→ 选本压缩包 → 安装完成后重载插件。
- **方式 B**：把压缩包解压到 `<AstrBot>/data/plugins/astrbot_plugin_points_center/`，确认 `metadata.yaml` 就在这个目录的根下，然后到后台重载插件。

> 目录名必须是 `astrbot_plugin_points_center`，不要改成别的，否则配置和数据目录会对不上。

## 2. 环境要求

- AstrBot `>=4.24.0,<5`（写在 `metadata.yaml` 的 `astrbot_version` 里，版本不符会被拦下）
- **无第三方依赖**：只用 Python 标准库 + AstrBot 自带 API，不需要 `pip install`
- 支持平台：QQ 官方机器人（`qq_official` / `qq_official_webhook`）、`aiocqhttp`、Telegram、Discord、飞书、钉钉
- 群消息里的按钮依赖 QQ 键盘能力；平台不支持时插件会自动退回纯文本，功能不受影响

## 3. 装好之后

1. 群里发 `/积分中心` 看分组菜单，发 `/签到` 试一次
2. 网页后台左侧会出现「积分中心」，在「兑换商店 / 回收商店 / 虚拟物品 / 抽奖」里配商品和奖池
3. 管理员：群里发 `/身份码` 拿自己的 32 位身份码，填进插件配置的 `admin_ids` / `ui_admin_ids`

## 4. 数据与升级

- 所有数据存在 `<AstrBot>/data/plugin_data/astrbot_plugin_points_center/`：`points.db`、`shop.json`、`recycle.json`、`card_shop.json`、`lottery.json`
- **升级插件不会清空数据**：覆盖插件目录或上传新压缩包后重载即可
- 备份就备份整个 `plugin_data/astrbot_plugin_points_center/` 目录

## 5. 从旧插件迁移

如果之前装过 `astrbot_plugin_daily_signin`、`astrbot_plugin_guess`、`astrbot_plugin_story_chain`、`astrbot_plugin_work_clock`，装好本插件后请把它们停用，避免同一条消息被两个插件重复发分。

## 6. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 群里没有按钮，只有文字 | 客户端或平台不支持 QQ 键盘，纯文本模式是正常降级 |
| 帮助卡片还是旧命令 | 帮助卡片是静态消息，重发 `/帮助 积分中心 抽奖` 才会更新 |
| 点抽奖按钮没反应 | 检查该奖池是否对本群开放、插件是否已重载 |
| 后台删除/切换没反应 | 按 `Ctrl+F5` 强制刷新后台页面，旧缓存里是过时的前端 |
| 数据想搬到另一台机器 | 复制整个 `plugin_data/astrbot_plugin_points_center/` 过去即可 |

## 7. 许可

MIT，见 `LICENSE`。
