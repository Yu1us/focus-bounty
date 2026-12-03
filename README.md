# 工作记账助手

Windows 后台托盘程序。它从本机 ActivityWatch 读取工作轨迹，按 Kimi 验收结果折算工时和奖励，并将账目写入 SQLite。

## Windows 安装与首日联调

1. 安装并启动 [ActivityWatch Windows 版](https://activitywatch.net/downloads/)。从 [官方入门页](https://docs.activitywatch.net/en/latest/getting-started.html#install-the-browser-extension) 安装与你使用的浏览器对应的 `aw-watcher-web`，并启用扩展。打开 `http://127.0.0.1:5600`，在原始数据页确认有窗口、AFK 和浏览器事件。Firefox 首次运行要在扩展中同意记录。默认 AFK 超时为 180 秒。若在 ActivityWatch 中调整过，把 `activitywatch.afk_timeout_seconds` 改成相同值。
2. 安装带 Tcl/Tk 的 [Python 3.11 或更新版本](https://www.python.org/downloads/windows/)。在 PowerShell 中运行以下命令。`Copy-Item` 用于首次创建配置。

   ```powershell
   Set-Location 'D:\Project\Life\work-ledger'
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item config.example.json config.json
   notepad config.json
   ```

3. 填写 `llm.api_key`，也可以通过当前进程的 `KIMI_API_KEY` 环境变量提供。按所用 API Key 选择端点和模型。

   | 接口 | `api_protocol` | `base_url` | `model` 示例 |
   |---|---|---|---|
   | Kimi Code 国内 | `openai` | `https://api.kimi.com/coding/v1` | `k3-256k` |
   | Kimi Code 国内 | `anthropic` | `https://api.kimi.com/coding/` | `k3-256k` |
   | Kimi 开放平台国内 | `openai` | `https://api.moonshot.cn/v1` | `kimi-k3` |

   `user_agent` 留空时使用 `WorkLedger-Windows/1.0`。自定义时填写实际客户端标识。Kimi Code 的会员权限面向编程场景，能否接受此应用的请求以账户实测为准。用于产品集成时，官方提供独立的开放平台 Key。修改配置后重启本程序。 [Kimi Code 接入文档](https://www.kimi.com/code/docs/#api-接入) · [Kimi 开放平台 API 文档](https://platform.kimi.com/docs/api/chat)

4. 先运行离线联调，在弹窗回答 `SUM`，查看约 12 分钟和 2 积分是否入账。然后运行 Kimi 联调，确认模型出题和评分。两次联调共用独立的 `data/ledger.test.sqlite3`，证据是模拟轨迹和程序绘制的样例 JPEG。

   ```powershell
   .\.venv\Scripts\python.exe main.py --test-quiz --offline
   .\.venv\Scripts\python.exe main.py --test-quiz
   .\.venv\Scripts\python.exe main.py --test-ledger --stats
   ```

5. 正常启动。右键系统托盘中的「工作记账助手」，可立即结算、查看统计、处理待验证账目、兑换或退出。保持 ActivityWatch 和浏览器扩展运行。ActivityWatch 断开时，托盘状态和终端会提示等待重连。

   ```powershell
   .\.venv\Scripts\python.exe main.py
   ```

## 日常命令

```powershell
.\.venv\Scripts\python.exe main.py --stats
.\.venv\Scripts\python.exe main.py --stats today
.\.venv\Scripts\python.exe main.py --stats week
.\.venv\Scripts\python.exe main.py --stats balance
.\.venv\Scripts\python.exe main.py --redeem 1.50 --note '咖啡'
.\.venv\Scripts\python.exe main.py --pending
.\.venv\Scripts\python.exe main.py --retry 1
.\.venv\Scripts\python.exe main.py --fallback 1
```

最后两个命令中的 `1` 是 `--pending` 显示的账目编号。加 `--test-ledger` 可对同一测试库执行这些命令。`--config` 支持指定另一份 JSON 配置。SQLite 的相对路径以配置所在目录为基准，默认是 `data/ledger.sqlite3`。

## 计时、截图和结算

- 只累计窗口事件与 `not-afk` 事件的实际重叠秒数。浏览器还须有时间重叠、标题匹配的扩展事件。域名按根域及子域匹配。工作域名或标题规则优先于娱乐规则，`privacy` 排除项优先于两者。浏览器扩展缺失或隐身标志无法确认时跳过对应网页。
- 每次截图间隔默认 8 分钟，启动后可在第一次符合条件时抓取。截图只取白名单窗口在活动显示器上的客户区，前台、几何范围或遮挡有变化时丢弃。可在 `capture.ignore_overlay_processes` 中填写允许忽略遮挡判定的轻量浮窗进程（如输入法候选窗、桌面挂件、护眼倒计时等，不可与 `privacy.exclude_processes` 重合）。浏览器截图需要 Windows 无障碍接口确认普通窗口和地址栏 URL，当前支持可核验的 Chromium 窗口。Firefox 等无法核验截图条件的浏览器可用已匹配白名单的普通网页轨迹出题。扩展标记为隐身的网页直接跳过。缓存只存 JPEG 字节，最近最多四帧，退出或进入验收时清空。发送给 Kimi 的工作网址去掉查询参数和片段。
- 区块净进度达到 45 分钟，或从托盘立即结算时，最多取最近三帧并出一至两题。AI 得分默认按 100% / 60% / 25% 折算。点「跳过」、按 Esc 或关闭题窗按 10% 入账。设有余额检查，兑换只允许到小数点后两位。
- 工作窗口内 AFK 达 4 分钟后恢复，或切入娱乐上下文连续停留至少 90 秒，可触发一次回忆提问，默认冷却 15 分钟。答到通过线（默认 80 分）即可继续。低于通过线或跳过时，按 `recall_penalty_mode` 和 `recall_penalty_value` 扣减本区块未结算进度，默认扣 5 分钟，最低扣至 0。`ratio` 模式接受 0 到 1 的小数。 [ActivityWatch check-in 边界触发参考](https://github.com/ActivityWatch/aw-watcher-checkin)
- 超时、接口不可用或结构错误时保留待验证账目。补测优先使用已保存的题目和作答，缺少题目时用轨迹重新出题。保底默认为 25%。拉回接口失败时也保存工时，生成一笔待验证结算。跨天或稍后补测的工时按原区块结束日期归属。本周从 Windows 本地时间周一开始。

## 工程目录

| 文件 | 用途 |
|---|---|
| `main.py` | 托盘与 CLI 入口、轮询与验收协调 |
| `focus.py` | 区块工时和拉回扣减计算 |
| `aw_tracker.py` | ActivityWatch REST、窗口/网页/AFK 关联 |
| `screen_capture.py` | Windows 前台校验、MSS 采样和 Pillow 压缩 |
| `llm_client.py` | Kimi 请求、结构校验与纯文本降级 |
| `ledger.py` | SQLite 工时与奖励账本 |
| `ui_popup.py` | tkinter 对话框、pystray 托盘 |
| `config.py`、`config.example.json` | 配置加载与默认模板 |
| `requirements.txt` | Python 依赖 |
