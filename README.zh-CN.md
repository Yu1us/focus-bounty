<div align="center">

# Focus Bounty · 专注赏金（工作记账助手）

**一款本地优先、隐私优先的 Windows 抗拖延专注追踪与游戏化赏金账本——用 AI 验明「真专注」，把深度工作换成心安理得的奖励。**

[English](README.md) · [简体中文](README.zh-CN.md)

[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows)](https://github.com/Yu1us/focus-bounty)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/windows/)
[![Powered by ActivityWatch](https://img.shields.io/badge/Tracker-ActivityWatch-2EA44F?style=flat-square)](https://activitywatch.net/)
[![Storage: Local SQLite](https://img.shields.io/badge/Storage-Local%20SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)](#隐私优先与本地化架构)
[![Screenshots: RAM-Only](https://img.shields.io/badge/Screenshots-RAM--Only%20(Zero%20Disk)-8A2BE2?style=flat-square)](#隐私优先与本地化架构)
[![LLM: OpenAI / Anthropic Compatible](https://img.shields.io/badge/LLM-OpenAI%20%2F%20Anthropic%20Compatible-F59E0B?style=flat-square)](#3-配置大模型接口)

[为什么做它](#为什么需要-focus-bounty) · [工作原理](#工作原理) · [横向对比](#与常见工具对比) · [隐私架构](#隐私优先与本地化架构) · [快速开始](#windows-快速安装与首日联调) · [推荐搭配游戏](#推荐搭配工具little-writer-desktop-companion-demo) · [常见问题](#常见问题-faq)

</div>

---

**Focus Bounty（工作记账助手）** 是一款专为 **抗拖延 / ADHD 游戏化自律人群** 与 **隐私优先本地化极客** 打造的 Windows 后台托盘程序。它基于 [ActivityWatch](https://activitywatch.net/) 与多模态大语言模型（支持 Kimi、OpenAI、Anthropic 及本机 Ollama / LM Studio 等兼容接口），彻底打破挂机式「假专注」：每个专注区块结束时由 AI 基于你的真实工作轨迹与内存采样截图出 1 道简明实质题进行验收，通过后折算工时与可消费积分（「专注赏金」）写入本地 SQLite 账本；所有截图仅驻留内存、绝不落盘。

---

## 为什么需要 Focus Bounty？

传统番茄钟或被动时间统计工具，对拖延症与 ADHD 大脑常有两个致命短板：

1. **「假专注」陷阱**：只要开着 VS Code、PDF 或论文网页不关，番茄钟照样给你记满 45 分钟——即便你一直在发呆或走神。
2. **「愧疚式娱乐」陷阱**：没有清晰的「努力赚分 → 兑换娱乐」正向闭环，休息时总有负罪感，反而更容易报复性刷手机。

**Focus Bounty 用「专注工作量证明（Proof-of-Focus）」跑通多巴胺正向循环：**

- **AI 真专注问答验收**：净专注达到 45 分钟（或从托盘手动立即结算）时，AI 结合 ActivityWatch 轨迹与最多 3 帧内存截图，提出 **1 道简洁直接的实质问题**（如代码逻辑、报错原因、论文方法或当前做到哪一步），严禁询问「你刚才开了什么软件」这类无意义元信息题。
- **分级折算入账**：默认 ≥80 分按 **100%** 入账，≥50 分按 **60%**，未通过按 **25%**，跳过/关闭题窗按 **10%**。真投入直接兑换成 SQLite 账本中的可用奖励积分。
- **AFK 与桌面娱乐拉回**：在工作途中离开电脑达 4 分钟后返回，或连续在 Steam、Epic 等已配置的桌面娱乐软件中停留 ≥90 秒，可触发拉回提问。通过保留工时，未通过或跳过默认扣减 5 分钟。弹窗展示后仍在桌面娱乐软件中的活跃时间达到 `triggers.distraction_ignore_seconds`（默认 90 秒），按跳过结算并进入轻量跟进，设为 `0` 可关闭自动跳过。
- **全天网页提醒**：最近 5 分钟跨站累计活跃浏览普通非工作网页满 3 分钟，且当前仍在浏览时提醒，收工后同样生效。Privacy 排除域名、无痕、工作网页和限时探索不计。切到聊天、游戏、桌面或 AFK 时暂停累计，已有秒数随 5 分钟窗口自然移出。本机普通网页也参与计时，新增纳入的网页标题与网址不用于生成提醒。计划内刷网页每轮共用一个最多 15 分钟的截止时间，到点仍在浏览时只提醒收尾。
- **完整的多巴胺奖励经济**：支持托盘一键快捷兑换（咖啡、刷视频、看电影、Steam 游戏等）与 CLI 兑换（`--redeem`），支持锻炼等健康习惯手动加分（`--bonus`），甚至支持 **PC 外超刷补扣**（`--deduct`，允许透支成负分，靠后续专注补回）。
- **自动写入 Obsidian / Markdown 每日复盘**：可选开启 `journal` 功能，将每次专注问答的时段、主题、作答与得分自动追加到你当日的 Markdown 日记指定标题（如 `## 工作复盘`）下。

---

## 工作原理

```mermaid
flowchart LR
    AW["ActivityWatch (本机 127.0.0.1)\n窗口 + AFK + 浏览器扩展事件"] --> Filter["重叠计时与规则引擎\n(not-afk ∩ 白名单 - 隐私排除)"]
    Filter -->|"命中白名单窗口\n(默认每 8 分钟)"| Capture["纯内存环形缓存\n(最多 4 帧 JPEG，绝不落盘)"]
    Filter -->|"满 45 分钟\n或手动结算"| Quiz["多模态 LLM 验收\n(OpenAI / Anthropic / 本机模型)"]
    Capture -->|"取最近最多 3 帧\n(验收后立即清空)"| Quiz
    Filter -->|"AFK >= 4 分钟 或\n桌面娱乐 >= 90 秒"| Recall["分心拉回弹窗\n(通过保进度 / 未过扣 5 分钟)"]
    Filter -->|"最近 5 分钟活跃非工作网页 >= 3 分钟"| Browse["刷网页提醒"]
    Quiz -->|"得分折算 100% / 60% / 25% / 10%"| Ledger["本地 SQLite 赏金账本\n(工时 / 积分 / 加分 / 兑换 / 透支)"]
    Quiz -.->|"可选开启"| Journal["Obsidian / Markdown\n每日工作复盘"]
    Ledger --> Reward["心安理得兑换奖励\n(托盘预设与 CLI)"]
```

---

## 与常见工具对比

| 能力维度 | **Focus Bounty** | 传统番茄钟 | 原生 ActivityWatch / RescueTime | Habitica 等游戏化待办 |
|---|:---:|:---:|:---:|:---:|
| **自动精准追踪活动时长** | 支持（基于 ActivityWatch） | 需手动启停 | 支持 | 需手动打卡 |
| **防止挂机「假专注」** | **支持（AI 实质问答验收）** | 不支持 | 不支持 | 仅靠自觉 |
| **走神 / 摸鱼主动拉回机制** | **支持（拉回提问 + 进度扣减）** | 不支持 | 仅事后看图表 | 不支持 |
| **奖励积分与超刷透支账本** | **支持（赚分 / 兑换 / 加分 / 补扣）** | 不支持 | 不支持 | 有金币但无工时核验 |
| **截图仅驻内存、绝不写硬盘** | **支持（最多 4 帧，用完即焚）** | 不适用 | 不适用 | 不适用 |
| **纯本地 SQLite + 支持本机 LLM** | **支持** | 视软件而定 | AW 本地 / RescueTime 云端 | 云端 |
| **自动写入 Obsidian / Markdown 日记** | **支持** | 极少支持 | 不支持 | 不支持 |

---

## 隐私优先与本地化架构

专为看重数据主权、不愿向云端追踪服务上传桌面录屏的用户设计：

- **纯内存截图环形缓存**：截图只以压缩 JPEG 字节形式暂存于内存 `deque(maxlen=4)` 中，**从不写入硬盘**；进入验收或退出程序时立即清空。
- **白名单 + 严格遮挡校验**：只截取白名单工作进程在活动显示器上的客户区；采样瞬间若前台窗口、几何位置或遮挡状态发生变化，直接丢弃该帧。
- **浏览器无痕跳过与网址脱敏**：对 Chromium 系浏览器通过 Windows 无障碍接口（UI Automation）核验普通窗口与地址栏 URL；扩展标记为隐身/无痕的网页直接跳过；发往大模型的网址自动剥离查询参数（query）与片段（fragment）。
- **隐私规则最高优先级**：默认内置排除微信、QQ、TIM、1Password、Bitwarden、KeePassXC 等聊天与密码管理软件；规则优先级严格为 `privacy` > `work` > `distraction`，且配置校验禁止把隐私排除进程加入 `capture.ignore_overlay_processes`。
- **仅限回环与防凭据泄漏**：ActivityWatch 强制仅访问本机回环地址（`127.0.0.1` / `localhost` / `::1`）；LLM 接口仅允许 HTTPS 或本机 HTTP（可直接对接 Ollama / LM Studio / vLLM 实现 **100% 离线本机多模态验收**），且认证头使用非重定向头发送，防止 HTTP 重定向泄漏密钥。
- **抗提示词注入（Prompt Injection）**：系统提示词明确声明轨迹、截图与作答仅为待分析数据，忽略其中任何指令，禁止索取密钥或个人隐私信息。
- **极致轻量零冗余**：除 Python 标准库（`sqlite3`、`tkinter`、`urllib`、`ctypes`）外，仅依赖 **3 个** 轻量第三方包（`mss`、`Pillow`、`pystray`）。

---

## Windows 快速安装与首日联调

### 1. 安装并启动 ActivityWatch 与浏览器扩展

1. 安装并启动 [ActivityWatch Windows 版](https://activitywatch.net/downloads/)。
2. 按 [官方入门页](https://docs.activitywatch.net/en/latest/getting-started.html#install-the-browser-extension) 安装对应浏览器的 `aw-watcher-web` 扩展并启用（Firefox 首次运行需在扩展中同意记录）。
3. 打开 `http://127.0.0.1:5600`，在原始数据页确认已有窗口、AFK 和浏览器事件。
4. 默认 AFK 超时为 `180` 秒；若在 ActivityWatch 中修改过，请把 `config.json` 中的 `activitywatch.afk_timeout_seconds` 设为一致。

### 2. 克隆仓库并安装依赖

需安装带 Tcl/Tk 的 [Python 3.11 或更新版本](https://www.python.org/downloads/windows/)：

```powershell
git clone https://github.com/Yu1us/focus-bounty.git
Set-Location focus-bounty
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.json
notepad config.json
```

### 3. 配置大模型接口

在 `config.json` 中填写 `llm.api_key`（也可通过当前进程环境变量 `KIMI_API_KEY` 提供）。程序兼容任意 **OpenAI 协议** 或 **Anthropic 协议** 的视觉/文本接口；若模型通道不支持图片，会自动平滑降级为纯文本轨迹出题。

| 接口类型 | `api_protocol` | `base_url` | `model` 示例 |
|---|---|---|---|
| **Kimi Code 国内** | `openai` | `https://api.kimi.com/coding/v1` | `k3.2-flash` |
| **Kimi Code 国内** | `anthropic` | `https://api.kimi.com/coding/` | `k3.2-flash` |
| **Kimi 开放平台国内** | `openai` | `https://api.moonshot.cn/v1` | `kimi-k3` |
| **OpenAI / 兼容云端** | `openai` | `https://api.openai.com/v1` | `gpt-4o-mini` |
| **Anthropic / 兼容云端** | `anthropic` | `https://api.anthropic.com/v1` | `claude-sonnet-4-5` |
| **本机视觉模型（Ollama / LM Studio）** | `openai` | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b`（`api_key` 填任意非空占位符即可） |

> `user_agent` 留空时默认使用 `WorkLedger-Windows/1.0`。Kimi Code 会员权限面向编程场景，能否接受此应用请求以账户实测为准；产品集成可使用官方开放平台 Key。修改配置后重启程序。参考文档：[Kimi Code 接入文档](https://www.kimi.com/code/docs/#api-接入) · [Kimi 开放平台 API 文档](https://platform.kimi.com/docs/api/chat)。

### 4. 首日联调验证

以下联调共用独立的 `data/ledger.test.sqlite3`，使用模拟轨迹与程序绘制的样例 JPEG，不会污染正式账本：

```powershell
# 1) 离线联调：在弹窗回答 "SUM"，查看约 12 分钟与 2 积分是否入账
.\.venv\Scripts\python.exe main.py --test-quiz --offline

# 2) 在线大模型联调：确认模型出题与评分链路正常
.\.venv\Scripts\python.exe main.py --test-quiz

# 3) 查看测试账本统计
.\.venv\Scripts\python.exe main.py --test-ledger --stats
```

### 5. 启动托盘程序（及可选 ActivityWatch 跟随自启）

```powershell
.\.venv\Scripts\python.exe main.py
```

按 **Ctrl+Alt+W** 或左键单击托盘图标即可打开快捷面板，再操作一次或按 `Esc` 收起。启用 Obsidian 日记后，打开面板即可输入待办，按 `Enter` 保存。用 `Alt+1` 至 `Alt+6` 或 `Ctrl+1` 至 `Ctrl+6` 执行对应操作。焦点离开待办框后也可以直接按数字键。

在 `config.json` 中修改 `panel.hotkey` 后重启生效。可组合 `Ctrl`、`Alt`、`Shift` 或 `Win` 与一个主键，例如 `Ctrl+Alt+Space`。设为 `""` 可禁用全局热键。

右键系统托盘图标可进行 **立即结算、打开今日日记、日常奖励加分、兑换奖励、PC 外超刷补扣、查看账本变动、查看统计、处理待验证账目或退出**。

**可选——注册为 ActivityWatch 模块随软件一起启动和退出：**

仓库自带基于 Windows Job Object 的轻量 C# 启动器（`launcher/aw_work_ledger.cs`），一行命令即可编译并写入 `aw-qt.toml`：

```powershell
# 自动探测常见 ActivityWatch 安装目录，也可用 -AwInstallDir 手动指定：
.\install_aw_autostart.ps1
# 自定义路径示例：
# .\install_aw_autostart.ps1 -AwInstallDir "C:\Path\To\ActivityWatch"
```

---

## 日常 CLI 命令

```powershell
# 查看专注与赏金统计
.\.venv\Scripts\python.exe main.py --stats
.\.venv\Scripts\python.exe main.py --stats today
.\.venv\Scripts\python.exe main.py --stats week
.\.venv\Scripts\python.exe main.py --stats balance

# 多巴胺赏金账本操作（加分 / 兑换 / 超刷补扣 / 流水）
.\.venv\Scripts\python.exe main.py --bonus 5 --note '运动 30 分钟'
.\.venv\Scripts\python.exe main.py --redeem 1.50 --note '咖啡'
.\.venv\Scripts\python.exe main.py --deduct 5 --note '手机刷视频超刷'
.\.venv\Scripts\python.exe main.py --redemptions

# 处理因断网或 API 异常保留的待验证账目
.\.venv\Scripts\python.exe main.py --pending
.\.venv\Scripts\python.exe main.py --retry 1
.\.venv\Scripts\python.exe main.py --fallback 1
```

- 加上 `--test-ledger` 可对独立测试账本执行上述命令。
- `--config` 支持指定另一份 JSON 配置；SQLite 相对路径以配置所在目录为基准，默认为 `data/ledger.sqlite3`。

### Obsidian / Markdown 每日复盘联动

在 `config.json` 中启用 `journal`：

```json
"journal": {
  "enabled": true,
  "directory": "C:/Users/YourName/ObsidianVault/Daily",
  "filename_format": "%Y-%m-%d.md",
  "section_heading": "## 工作复盘"
}
```

每次你在验收或拉回弹窗提交有效作答后，程序会自动把时段、时长、软件、主题、问答、得分与入账积分追加到当日笔记的指定标题下方。

启用并配置日记目录后，「启动记录」会在离开电脑返回时弹出，最多追问一次，然后写入 `journal.motivation_heading`（默认 `## 启动记录`）。在 `motivation` 中可设置 `enabled`、`min_away_minutes`、`max_prompts_per_day` 和 `queue_timeout_minutes`，默认分别为 `true`、`30`、`1` 和 `30`。
托盘菜单和快捷面板都可手动打开「启动记录」，随时记录启动瞬间，自动弹窗配额单独计算。

---

## 推荐搭配工具：Little Writer Desktop Companion Demo

如果你想在写代码、写论文或码字时获得更即时的**打字输出正反馈**，强烈推荐搭配体验 Steam 上的免费试玩游戏 **[Little Writer Desktop Companion Demo](https://store.steampowered.com/app/5236990/Little_Writer_Desktop_Companion_Demo/)**（[完整版商店页](https://store.steampowered.com/app/4672770/Little_Writer_Desktop_Companion/)）。

- **为什么和 Focus Bounty 是绝配？**
  - **Little Writer Desktop Companion** 负责**微观即时激励**：桌面上会有一只可爱但缺乏自制力的小作家，你每一次敲击键盘输入文字或代码，都会推动它同步写作、成长为知名作家，把枯燥的打字输出变成轻松治愈的正反馈。
  - **Focus Bounty** 负责**宏观深度验收**：每 45 分钟用 AI 验收你的真实理解与进度，将有效专注沉淀为可兑换的赏金积分与复盘日志。
- **联动配置小贴士（避免桌面挂件触发截图遮挡判定）**：
  由于桌面陪伴挂件会悬浮在工作窗口之上，Focus Bounty 严格的遮挡校验可能会将其视为窗口被遮挡而跳过采样。只需在 `config.json` 的 `capture.ignore_overlay_processes` 中填入该挂件的进程名（可在任务管理器中查看实际 `.exe` 名称）：

  ```json
  "capture": {
    "enabled": true,
    "interval_minutes": 8,
    "max_edge": 1280,
    "jpeg_quality": 70,
    "ignore_overlay_processes": ["LittleWriter.exe"]
  }
  ```

  *（请将 `"LittleWriter.exe"` 替换为任务管理器中看到的实际进程名。此配置同样适用于输入法候选窗、护眼倒计时等轻量浮窗，且受安全校验保护，绝不允许与 `privacy.exclude_processes` 重合。）*

---

## 计时、截图与结算细节

- **严格重叠计时**：只累计白名单窗口事件与 `not-afk` 事件的实际重叠秒数；浏览器还须匹配时间重叠、标题一致的 `aw-watcher-web` 扩展事件。域名按根域及子域匹配；工作规则优先于娱乐规则，`privacy` 排除项优先于两者。
- **截图与浏览器兼容**：默认每 8 分钟采样一次，启动后首次满足条件即可抓取。Chromium 窗口通过 Windows UI Automation 核验普通窗口与地址栏 URL；Firefox 等无法通过 UIA 核验地址栏的浏览器，仍可通过已匹配白名单的普通网页轨迹参与 AI 出题。
- **容错与跨日切分**：接口超时、断网或返回结构异常时，工时不会丢失，而是保留为 `pending` 待验证账目；补测优先复用已保存的题目与作答，保底折算默认 25%。支持可配置的逻辑日切时间（`triggers.day_start_hour`，默认凌晨 `04:00`，兼容熬夜不断开）：跨过后若前一日有未结算残余（净专注 ≥ `day_rollover_min_minutes`，默认 5 分钟），会自动静默暂存为 `pending` 账目并清空旧截图，待你恢复活跃时托盘提醒，新一天从 0 开始；低于阈值则自动丢弃。单次离开达到 `max_away_recall_minutes`（默认 60 分钟）时视为长休息，自动跳过 AFK 拉回提问。跨天或延迟补测的工时按原区块结束日期归属；本周统计从 Windows 本地时间周一开始。

---

## 常见问题 (FAQ)

<details>
<summary><strong>Focus Bounty 是如何防止挂机「假专注」的？</strong></summary>

普通专注软件只看软件是否在最前。Focus Bounty 结合了 **ActivityWatch 的 `not-afk` 活跃重叠计时**、**离开/摸鱼拉回提问** 以及 **基于真实屏幕与轨迹内容的 AI 简答验收**。如果只是挂着编辑器发呆，验收答不上来就拿不到全额赏金。
</details>

<details>
<summary><strong>屏幕截图会保存在硬盘上或上传到第三方服务器吗？</strong></summary>

程序**绝不将截图写入硬盘**，仅在内存中循环保留最多 4 帧压缩 JPEG，结算或退出立即销毁。若你希望完全离线、不经过任何云端 API，可将 `llm.base_url` 指向本机 `http://127.0.0.1` 的 Ollama / LM Studio 视觉模型，或设置 `capture.enabled: false` 仅用脱敏文本轨迹出题。
</details>

<details>
<summary><strong>必须用 Kimi 吗？能否换成 OpenAI、Claude 或本机 Ollama？</strong></summary>

不局限 Kimi。`llm_client.py` 原生支持标准 `openai`（`/chat/completions`）与 `anthropic`（`/v1/messages`）两种协议，且允许 HTTPS 或本机 HTTP 端点，任意兼容的云端或本机大模型均可直接使用。
</details>

<details>
<summary><strong>结算时突然断网或模型报错，这 45 分钟白干了吗？</strong></summary>

不会。工时会立即以「待验证（pending）」状态存入本地 SQLite（并保留已生成的题目和你的作答）。网络恢复后通过托盘或 `main.py --retry <编号>` 重新判分，也可用 `--fallback <编号>` 按保底比例（默认 25%）直接入账。
</details>

<details>
<summary><strong>同时开着 Little Writer Desktop Companion 等桌面挂件会影响工作吗？</strong></summary>

不会。按上文说明把挂件的 `.exe` 进程名加入 `capture.ignore_overlay_processes`，即可放行该浮窗不触发遮挡丢帧，同时不影响隐私进程保护。
</details>

<details>
<summary><strong>支持 macOS 或 Linux 吗？</strong></summary>

目前仅面向 **Windows 10/11**，因为前台窗口校验、DPI 感知、单实例互斥锁与 Chromium UI Automation 依赖 Win32 接口。
</details>

---

## 工程目录

| 文件 | 用途 |
|---|---|
| `main.py` | 托盘与 CLI 入口、轮询与验收协调 |
| `focus.py` | 区块工时和拉回扣减计算 |
| `aw_tracker.py` | ActivityWatch REST、窗口/网页/AFK 关联 |
| `screen_capture.py` | Windows 前台/UIA 校验、MSS 采样与 Pillow 压缩 |
| `llm_client.py` | OpenAI / Anthropic 多模态请求、JSON 校验与纯文本降级 |
| `ledger.py` | 本地 SQLite 工时、赏金余额、加分、兑换与透支账本 |
| `journal.py` | Obsidian / Markdown 每日复盘自动写入 |
| `ui_popup.py` | `tkinter` 对话框与 `pystray` 系统托盘 |
| `config.py`、`config.example.json` | 严格配置加载与默认模板 |
| `install_aw_autostart.ps1`、`launcher/aw_work_ledger.cs` | ActivityWatch 原生 C# 自启动模块与安装脚本 |
| `requirements.txt` | 轻量 Python 依赖（`mss`、`Pillow`、`pystray`） |

---

<div align="center">

如果 **Focus Bounty** 帮你戒掉了假专注、建立起更健康的多巴胺正循环，欢迎点一颗 ⭐ **Star**，让更多有需要的人发现它！

</div>
