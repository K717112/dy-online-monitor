# 抖音好友在线监控

记录抖音互关好友的在线状态 / 上下线时段。这里有两套独立实现，按需选一个用：

| 目录 | 形态 | 依赖 | 适合 |
|---|---|---|---|
| [`extension/`](extension/) | Chrome / Edge 扩展（MV3） | 浏览器 | 习惯用浏览器、只想在看板上看到在线状态 |
| [`monitor/`](monitor/) | Windows 本地 Python 工具（无浏览器） | Python 3.9+ | 想长期后台跑、落 SQLite、局域网看板、开机自启 |

两套工具**都只使用你自己登录账号在网页端能看到的数据**，运行时的 `sessionid` / 好友列表 / 采样记录 / 配置里的密码都不会进这个仓库（见 `.gitignore`）。

## extension/ — 浏览器扩展版

基于 [HardFault-s/DyOnlineRecoder](https://github.com/HardFault-s/DyOnlineRecoder) 改进：

- 点扩展图标弹出界面管理监控名单（不需要改代码）
- 每个目标支持多个别名 → 好友改昵称不断档，CSV 统一写成固定备注名
- 打开 `https://www.douyin.com/?dyrec=1` 的标签页会自动维持「消息」面板并每分钟采样
- 修了写入时机、存储配额、CSV 转义等问题

安装：`edge://extensions` → 开发人员模式 → 加载解压缩的扩展 → 选 `extension/` 文件夹。详见 [`extension/README.md`](extension/README.md)。

## monitor/ — Windows 本地版（无浏览器）

- 用 `sessionid` 直接查 `last_active_time`，每 60 秒采样，≤60 秒内活跃判在线
- SQLite 落库：`observations`（每次采样）、`sessions`（上线/下线/时长）、`events`（切换事件），同时保留 CSV
- 自带本地看板（可绑局域网 + 密码登录），支持任务计划开机自启（`pythonw`，无窗口）
- 只依赖 Python 标准库

快速开始：

```powershell
cd monitor
python douyin_monitor.py set-session     # 粘贴 sessionid（不回显）
python douyin_monitor.py probe           # 登录校验
python douyin_monitor.py friends         # 拉互关好友
python douyin_monitor.py run --once      # 采样一次
python douyin_monitor.py run             # 长期运行 + 看板 http://127.0.0.1:18990/
```

配置、看板密码、数据库表结构、计划任务见 [`monitor/README.md`](monitor/README.md)。

## 原理与致谢

- 在线口径 / 接口用法参考 [abduallahkhan981-ai/douyin-online-loon](https://github.com/abduallahkhan981-ai/douyin-online-loon) 与 [xxvcc/douyin-presence-monitor](https://github.com/xxvcc/douyin-presence-monitor)
- 扩展版基于 [HardFault-s/DyOnlineRecoder](https://github.com/HardFault-s/DyOnlineRecoder)
- 看板界面参考了 [Tabler](https://github.com/tabler/tabler)（深色仪表盘布局与中性色阶）、[Uptime Kuma](https://github.com/louislam/uptime-kuma)（近24小时状态时间轴）和 [Lucide](https://github.com/lucide-icons/lucide)（图标，1.5 描边）
- 使用的是抖音网页内部接口 / DOM，非公开 API，随时可能因改版失效；仅供个人自用

## License

MIT
