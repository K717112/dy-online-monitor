# 抖音好友在线监控（Windows 本地版，无浏览器）

用 Python 直接读取抖音互关好友的在线状态，常驻后台、落 SQLite、自带局域网看板；不需要浏览器扩展，也不需要一直开着抖音网页。

## 特性

- 每 60 秒调用 `last_active_time` 接口采样；按「命中 + 容忍 + 回填下线时间」规则判定在线
- SQLite 落库：`observations` / `sessions` / `events`，同时保留 CSV
- 局域网看板：密码登录；桌面、iPad、手机自适应；支持在 iPad / iPhone 主屏幕上以独立 Web App 方式打开
- 看板功能：备注内联编辑、特别关注置顶、近24小时在线次数/时长、48 格时间轴明细、长按隐藏好友（临时删除 / 1、3、7、30 天内不再显示）并可随时恢复显示
- 不需要常驻浏览器或打开抖音页面；只依赖 Python 标准库（Python 3.9+）
- Windows 计划任务开机自启（`pythonw`，无窗口）

## 快速开始

```powershell
cd monitor
python douyin_monitor.py set-session     # 粘贴 sessionid（不回显）
python douyin_monitor.py probe           # 登录校验
python douyin_monitor.py friends         # 拉互关好友
python douyin_monitor.py run --once      # 采样一次
python douyin_monitor.py run             # 长期运行 + 看板 http://127.0.0.1:18990/
```

配置、看板密码、数据库表结构、计划任务和看板说明见 [`monitor/README.md`](monitor/README.md)。

## 目录结构

- `monitor/douyin_monitor.py`：主程序 + 内嵌看板（HTML/CSS/JS 都在这一个文件里）
- `monitor/assets/`：Web App 图标（`apple-touch-icon.png`、`icon-192.png`、`icon-512.png`）
- `monitor/config.example.json`：配置示例
- `monitor/tools/`：Windows 计划任务安装/控制脚本
- `monitor/README.md`：完整文档

## 原理与致谢

- 在线口径 / 接口用法参考 [abduallahkhan981-ai/douyin-online-loon](https://github.com/abduallahkhan981-ai/douyin-online-loon) 与 [xxvcc/douyin-presence-monitor](https://github.com/xxvcc/douyin-presence-monitor)
- 看板界面参考了 [Tabler](https://github.com/tabler/tabler)（深色仪表盘布局与中性色阶 / Datagrid 自适应布局）、[Uptime Kuma](https://github.com/louislam/uptime-kuma)（近24小时状态时间轴）和 [Lucide](https://github.com/lucide-icons/lucide)（图标，1.5 描边）
- 使用的是抖音网页内部接口，非公开 API，随时可能因改版失效；仅供个人自用

## License

MIT
