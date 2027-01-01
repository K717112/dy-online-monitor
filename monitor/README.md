# 抖音好友在线监控（Windows 本地版，不需要常驻浏览器）

用抖音网页版的登录态（Cookie `sessionid`）直接查好友的 `last_active_time`：

- 每 60 秒采样一次；
- 按「命中 + 容忍 + 回填下线时间」三层规则判定在线（见下面「在线判定规则」）；
- 不需要开着浏览器、不需要打开抖音页面或「消息」面板。

原理参考了这两个项目（感谢）：

- [abduallahkhan981-ai/douyin-online-loon](https://github.com/abduallahkhan981-ai/douyin-online-loon)（Loon 插件：`last_active_time` 判定口径）
- [xxvcc/douyin-presence-monitor](https://github.com/xxvcc/douyin-presence-monitor)（只带 `sessionid` 调 `active/status` 的用法）

只依赖 Python 标准库（Python 3.9+ 即可），不需要 `pip install`。

---

## 快速开始

```powershell
# 1) 保存登录凭证（交互输入，不回显）
python douyin_monitor.py set-session

# 2) 校验登录态（能打印出抖音昵称就成功）
python douyin_monitor.py probe

# 3) 拉一次互关好友列表 → data\friends.json
python douyin_monitor.py friends

# 4) 只采样一次
python douyin_monitor.py run --once

# 5) 长期运行（轮询 + 看板）
python douyin_monitor.py run
```

### 如何取得 `sessionid`

浏览器登录 `https://www.douyin.com/` → 按 `F12` → `应用 (Application)` → 左侧 `Cookie` → `https://www.douyin.com` → 找到名为 `sessionid` 的一行（32 位十六进制）→ 复制它的值。

或者把任意抖音接口请求「复制为 cURL (bash)」存成文本文件，再 `python douyin_monitor.py parse-curl 文件`，脚本会自动从 Cookie 里提取 `sessionid` 并保存（好友列表不需要模板，直接接口就能拉）。

> `sessionid` 等同账号登录态：只保存在本机 `data\sessionid.txt`，不要提交到 git、不要发给别人。它会过期，过期后 `probe` / 看板会报「用户未登录」，重新登录后再跑一次 `set-session` 即可。

## 配置：`config.json`

把 `config.example.json` 复制成 `config.json` 再改：

```json
{
  "host": "127.0.0.1",
  "dashboard_password": "",
  "interval_seconds": 60,
  "online_window_seconds": 60,
  "online_hold_seconds": 200,
  "friends_refresh_minutes": 30,
  "use_auto_friends": true,
  "port": 18990,
  "targets": []
}
```

| 字段 | 说明 |
|---|---|
| `host` | 看板绑定地址，默认 `127.0.0.1`（仅本机）；要给手机/局域网看就设 `0.0.0.0`，同时**务必设置 `dashboard_password`**（`0.0.0.0` 且密码为空时会自动退回 `127.0.0.1`） |
| `dashboard_password` | 看板登录密码；改完要重启进程生效 |
| `interval_seconds` | 采样间隔（秒），建议 ≥ 60 |
| `online_window_seconds` | 「命中」窗口：`last_active_time` 距今多少秒内算本轮命中（默认 60） |
| `online_hold_seconds` | 「容忍」：最后一次命中后多少秒内仍算在线（默认 200，防接口 4~5 分钟刷新一次造成的假闪断） |
| `friends_refresh_minutes` | 自动好友列表多久重拉一次（默认 30 分钟） |
| `use_auto_friends` | 是否自动用互关好友列表；设 `false` 则只用 `targets` |
| `port` | 看板端口，被占用会自动试 +1 到 +9 |
| `targets` | 手动目标/备注映射：`[{"name": "备注名", "sec_uid": "MS4wLjABAAAA..."}]`；同名 `sec_uid` 在自动列表里会用这里的 `name` 覆盖昵称（写入 CSV/看板/数据库的名字就变成你设的备注） |

**限制**：只对互关好友有效；对方若在抖音隐私设置里隐藏了在线状态，接口查不到（会一直显示离线）。`last_active_time` 是「最近活跃时间」，不是精确的在线/下线时刻。

### 时段口径

- `sessions.start` = 变为在线的第一次「命中」采样时间；
- `sessions.end` = 确认下线时，回填到最后一次命中之后第一次未命中的采样时间；
- 容忍期（最多 `online_hold_seconds`）内显示在线，但不会把时长算到确认下线的时刻；
- 监控停机 >5 分钟时，旧时段按最后可靠时间收尾；停机期间不算在线。

## 看板

- 本机：`http://127.0.0.1:18990/`
- 局域网：`http://<本机局域网IP>:18990/`（`ipconfig` 查看 IP；Windows 防火墙需放行）
- 打开页面先看到登录页，输入 `dashboard_password` 后下发 HttpOnly Cookie `dy_auth`（24 小时有效；进程重启后要重新登录）
- 未登录时 `/api/state` 返回 `401`
- 页面上能看到：当前在线人数、每个好友在线/离线、在线起始、最近活跃、最近上下线事件；每 15 秒刷新

### 看板功能

- 界面参考：Tabler（深色布局与中性色阶）、Uptime Kuma（近24小时时间轴）、Lucide（图标）
- 手机适配：宽度 ≤700px 时好友表格自动变成卡片式（第一行：好友 + 状态；第二行：在线情况 + 近24小时），不再需要横向滑动；>700px 保持表格（iPad 竖屏 768 / 横屏 1024 与桌面布局不变）。布局参考 Tabler 的 Datagrid（Label/value 对随宽度自动重排成网格）
- 列表列：**好友**（默认显示备注；没备注显示接口昵称；名字过长用省略号，悬停看全名/原昵称）、**状态**、**在线情况**（在线：`已在线 X 小时 Y 分钟` + `今天/昨天 HH:MM:SS 上线`；离线：`X 分钟前` + `最近活跃 今天/昨天 HH:MM:SS`）、**近24小时**（滚动 24 小时内的在线次数 + 累计在线时长：主显示时长，小字显示次数；点击该格弹出明细：共 X 次、累计时长、在线占比，顶部有 24 小时时间轴——48 个 30 分钟色块，绿色=在线、深灰=离线，部分在线按占比调透明度，悬停/点击色块看时段，下方标 `24小时前 … 现在`，灵感来自 Uptime Kuma 心跳条；时间轴下方逐条列出 `今天/昨天 HH:MM:SS - 今天/昨天 HH:MM:SS`（进行中显示「至今」）及该次时长）
- 排序：在线在上、离线在下；两组内部特别关注置顶，其余按名字排序；同一小组里有数据的在前，「未知」的排在最后
- 改备注：点好友名旁的铅笔图标 → 输入备注（留空则显示原昵称）→ 保存/取消（Enter 保存、Esc 取消）；写回 `config.json` 的 `targets`，该好友历史 `observations` / `sessions` / `events` 里的名字同步改成新备注
- 时间显示：今天/昨天显示 `今天/昨天 HH:MM:SS`，更早 `YYYY-MM-DD HH:MM:SS`；「最近上下线」为 `X 小时 Y 分钟前（今天/昨天 HH:MM:SS）`，超过 1 天 `YYYY-MM-DD HH:MM`；下线事件后附「本次共计上线 X 分钟」或「本次共计上线 X 小时 Y 分钟」
- **特别关注**：点好友名前的 `☆` → 金色 `★` + 该行浅金底（存 `config.json` 的 `starred` 列表）；列表里特别关注在在线/离线各自分组内置顶；下方「最近上下线」也置顶 ta 的最近一次上下线（金色卡片 + `★ 特别关注` 标签）——如果当前在线，则置顶当前这次上线的上线时间
- 特别关注接口：`POST /api/star`，body `{"sec_uid":"...","starred":true|false}`（需要已登录 Cookie；未登录返回 401）
- 隐藏好友（仅 UI 层）：长按某位好友（手机/鼠标按住约 0.55 秒；桌面也可右键）弹出隐藏对话框，可选「临时删除（下次上线后自动恢复）」「1 / 3 / 7 / 30 天内不再显示」；只写 `config.json` 的 `hidden`，不删除 SQLite/历史数据，隐藏期间也不会出现在「最近上下线」；好友面板底部显示「已隐藏 N 位好友 · 管理」，可随时恢复显示
- 目标清理：每轮采样会把已不在当前监控目标里的旧用户从 `state.json` 清掉（SQLite 历史保留），已移除的目标不再一直占用面板
- 写入接口：`POST /api/remark`，body `{"sec_uid":"...","remark":"..."}`（需要已登录 Cookie；未登录返回 401）
- 隐藏接口：`POST /api/hide`，body `{"sec_uid":"...","mode":"until_online"}` 或 `{"sec_uid":"...","mode":"days","days":7}`；恢复接口 `POST /api/unhide`，body `{"sec_uid":"..."}`（都需要已登录 Cookie）
- 保存后：配置写入 `config.json`，**下一轮采样（≤60 秒）生效**（轮询进程每轮都会重新读配置）；连续保存不会互相覆盖（config 写入有锁）
- 编辑备注时，15 秒自动刷新会暂停重绘表格，不会打断输入

### iPad / iPhone 添加到主屏幕（独立 Web App 模式）

- 看板已带 Web App Manifest（`/manifest.webmanifest`，`display: standalone`）和 iOS 图标（`/apple-touch-icon.png`、`/icon-192.png`、`/icon-512.png`，源文件在 `assets/`）
- 用法：用 **Safari** 打开 `http://<本机局域网IP>:18990/` → 等页面加载完 → 点分享 → 「添加到主屏幕」→ 名称显示「在线监控」，图标是绿色「在」+ 金色星标；从主屏幕启动时没有 Safari 地址栏，是独立窗口
- 之前加过的书签图标先删掉；Safari 里关掉页面重新打开再添加（iOS 会缓存 manifest 和图标）。必须用 Safari（Chrome/Edge 的分享菜单不走这套 manifest 安装）
- 独立窗口第一次打开仍需登录；Cookie 存在 Web App 自己的容器里，24 小时后重新登录
- 这些只在 `<head>` 里加标签，桌面/普通浏览器里的看板样式不变

## 在线判定规则（防闪断）

抖音的 `last_active_time` 大约每 4 分钟刷新一次。用一段 **1 小时 44 分钟的连续在线实测**（27 次命中）来看：

- 刷新间隔基本都是 240 秒（偶有 209 秒）；
- 两次「命中」的采样间隔 180~244 秒，命中之间连续未命中最多 3 次；
- 容忍 180 秒在这段时间会误判离线 11 次（几乎每轮都闪断）；200 秒以上就不会，240 秒以上有余量。

如果 60 秒采样、而「在线」只认 60 秒内的 `last_active_time`，就会看到「判在线 → 下一分钟判离线 → 3 分钟后再上线」的假闪断。

现在的规则（三层）：

| 规则 | 条件 | 结果 |
|---|---|---|
| 1. 命中 | 本次采样时 `last_active_time` 距今 ≤ `online_window_seconds`（默认 60s） | 本轮记为「命中」；若上一轮是离线，则**上线时间 = 本次采样时间** |
| 2. 容忍 | 距最后一次命中 ≤ `online_hold_seconds`（默认 200s） | 即使这轮没命中，**仍算在线**（允许接口短暂没数据） |
| 3. 确认下线 | 距最后一次命中 > `online_hold_seconds` | 判离线；**下线时间回填**到最后一次命中之后**第一次未命中**的那次采样时间 |

例：12:00 命中 → 12:01/12:02/12:03/12:04 未命中 → 12:05 未命中且已超过容忍 → 判离线，下线时间记 **12:01**（不是 12:05）。
如果 12:04 那次又命中了，则整段继续，不产生下线/上线。

- `observations.online` 记录的是**本轮是否命中**（规则 1）；`sessions` 才是按上面规则算出的时段。
- 监控停过超过 5 分钟：未结束的时段按「最后一次未命中时间 → 最后一次命中时间 → 上次采样时间」的顺序取最可靠的时间收尾，恢复后重新判定，不把停机时间算成在线。
- **为什么默认是 200s**：1h44m 连续在线实测里，「最后一次命中到下一次命中之间的最后一次未命中采样」最晚在 +184 秒出现；180s 只差几秒就会误判（实测 11 次假离线）。200s 刚好越过这个下限，误判离线的概率低，也不会让「其实已经离线但仍显示在线」的时间拖太长（约多等 1 个采样周期）。300s 更保守，但离线和显示都会再多等约 100s。要调就在 `config.json` 改 `online_hold_seconds`。

## 数据存储

每次采样写两份：

1. `data\DouyinOnline.csv`（追加）：`时间(UTC),好友,状态,在线,原始状态` —— 兼容简单表格分析；
2. `data\monitor.db`（SQLite）：

| 表 | 字段 | 说明 |
|---|---|---|
| `observations` | `id, ts, time_utc, time_bj, sec_uid, name, online, status, last_active, raw` | 每次采样、每个好友一行 |
| `sessions` | `id, sec_uid, name, start_ts, end_ts, duration_sec, start_bj, end_bj, ongoing` | 上下线时段；`start` = 首次命中时间，`end` = 首次未命中时间（回填），`ongoing=1` 表示还在线 |
| `events` | `id, ts, time_bj, sec_uid, name, type, last_active` | `online` / `offline` 切换事件 |

- 时段口径：上线时间 = 第一次「命中」的采样时间；下线时间 = 最后一次命中之后第一次未命中的采样时间；容忍期内仍显示在线但时长不虚增；**误差 ±1 分钟**；
- 监控停过（距上次采样 > 5 分钟）时，未结束的时段会按最后一次采样时间关闭，不虚增时长；
- 首次启用时，如果库是空的而 CSV 有旧数据，会自动把 CSV 导入并重建时段；
- 数据以 `data\` 为准，不要提交到 git。

常用查询：

```sql
-- 最近 20 段在线时段
SELECT name, start_bj, end_bj, duration_sec, ongoing FROM sessions ORDER BY start_ts DESC LIMIT 20;

-- 某人某天
SELECT start_bj, end_bj, duration_sec, ongoing FROM sessions
WHERE name = '备注名' AND start_bj LIKE '2026-12-25%' ORDER BY start_ts;

-- 每天在线总时长（分钟，只算已结束的时段）
SELECT substr(start_bj,1,10) AS day, ROUND(SUM(duration_sec)/60.0,1) AS minutes
FROM sessions WHERE ongoing=0 GROUP BY day ORDER BY day;
```

命令行看统计：

```powershell
python douyin_monitor.py stats --limit 20
```

## 开机自启（Windows 计划任务）

`tools\install_task.ps1` 会注册一个计划任务 `DouyinOnlineMonitor`：**AtStartup（开机即启动，不用等登录）**，以 `Administrator` 的 S4U 身份、无窗口 `pythonw.exe` 运行，失败自动重启 3 次。需要管理员 PowerShell：

```powershell
# 以管理员身份运行 PowerShell 后
powershell -ExecutionPolicy Bypass -File tools\install_task.ps1

# 手动启动 / 停止（管理员）
Start-ScheduledTask -TaskName DouyinOnlineMonitor
Stop-ScheduledTask  -TaskName DouyinOnlineMonitor

# 取消自启并删除任务
Unregister-ScheduledTask -TaskName DouyinOnlineMonitor -Confirm:$false
```

- `tools\task_ctl.ps1 -Action stop|start|restart` 是带"清掉残留 pythonw"的便捷脚本
- 运行日志：`data\monitor.log`
- 单实例锁：`data\monitor.lock`，已有实例在跑时第二次启动会直接退出（不会重复轮询，也不会漂到下个端口）
- 账号名不是 Administrator 的机器：把 `install_task.ps1` 里的 `-UserId "Administrator"` 改成你的 Windows 用户名（或改回 AtLogOn 交互式触发）

## 已知限制

- 非公开接口：`spotlight/relation`、`active/status` 可能随时改版失效；
- 需要 `sessionid` 有效；过期要重新登录获取；
- 语义是「最近活跃」，不是精确在线/精确下线时间；容忍期内显示在线，确认下线后下线时间会回填；
- 请求频率建议 ≥60 秒一次，别调快；
- 仅供个人（监控自己的账号、查看自己可见的数据）使用。
