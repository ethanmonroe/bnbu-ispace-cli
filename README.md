# bnbu-ispace-cli

**中文** · [English](#english)

专为 **AI Agent / Grok Bot** 与 **Linux VPS 7×24 运行**设计的 **北师香港浸会大学（BNBU）全功能纯 HTTP CLI**（同时支持可选 MCP Server）。

针对 ITSC 给 Moodle Mobile (`moodle_mobile_app`) 加上管理员白名单导致传统 Token 登录失效的问题，本项目将 iSpace 底层全面重构为 **Moodle 4.1 原生网页 JSON 接口（`lib/ajax/service.php`）+ `core_session_touch` 心跳保活 + 永久只读 `.ics` 日历兜底**，并完整融合了学校邮箱（腾讯企业邮 ActiveSync）、MIS（课表/成绩/GPA/教学评估）、OA 请假与 SQLite 增量新通知追踪。

> 非官方工具，仅访问你本人账号有权限查看的内容。MIS / OA、腾讯企业邮 ActiveSync 与 SQLite 通知状态模块参考并基于 MIT 协议的 [genshinkleenahida/bnbu-portal-mcp](https://github.com/genshinkleenahida/bnbu-portal-mcp)。

---

## 核心特性

- **零 Browser Use / 零 Computer Use**：核心 iSpace 模块纯 Python 3 标准库发 HTTPS 请求（~15MB 内存、~0.3s 响应），默认输出超紧凑文本，极省 Agent Token，任意命令支持 `--json`。
- **双模式认证（按场景任选）**：
  - **自动重登模式（推荐本机 / 私人 VPS）**：运行一次 `ispace login` 把账号密码存进系统钥匙串（macOS Keychain / Windows 凭据管理器，或无头 Linux 环境变量 `ISPACE_USERNAME`/`ISPACE_PASSWORD`）。被踢下线或休眠超过 2 小时后**无感自动重登**（支持标准 Moodle 表单 + BNBU SSO SM2 自动回退），并内置**单次防锁号熔断**（密码错误或遇到验证码立即停手，绝不锁号）。
  - **零密码模式（适合公网 VPS）**：VPS 上不存 BNBU 密码，只存 `0600` 权限的 `MoodleSession` Cookie 与永久 `.ics` 日历链接，配合 `core_session_touch` 30 分钟心跳保活。
- **持续在线 + 防风控熔断**：
  - `ispace keepalive` 每 30 分钟调用 Moodle 原生 `core_session_touch` 刷新 7200 秒滑动超时；
  - 内置本地 TTL 缓存（3–30 分钟）+ 400ms 单线程节流；
  - 一旦会话失效立即**本地熔断**（退出码 `2`），停止无效重试并可发送单次 Webhook 告警，同时 `ispace ddl` 自动降级到永久 `.ics` 通道不断线。
- **全套 BNBU 校园能力**：
  - **iSpace**：课程列表、完整章节课件树、作业列表与提交/评分状态、DDL（带 `.ics` 兜底）、跨课公告、页面正文、文件夹清单与 ZIP/课件下载、站内通知、跨课关键词检索（`search-text` 默认搜考试/期中/期末/exam/quiz）。
  - **增量新通知（`new-notices` / `watch`）**：SQLite 记录已读状态，合并 iSpace 公告、站内通知、新邮件与临近 DDL 提醒。
  - **学校邮箱（`mail`）**：腾讯企业邮 **Exchange ActiveSync（HTTPS）**（`ex.exmail.qq.com`），支持客户端专用密码，免受 IMAP/SMTP 端口封锁；发信必须带 `--confirm`。
  - **MIS & OA（可选）**：课表、成绩与 GPA、教学评估查询/提交、OA 请假记录与表单字段。
  - **可选 MCP Server**：安装 `[mcp]` 扩展后运行 `ispace serve` 即可作为 MCP 服务器使用。

---

## 安装

### 方式 1：用 `uv` / `pip` 一键安装（含 iSpace + 邮箱 + MIS/OA 全功能）

```bash
uv tool install git+https://github.com/ethanmonroe/bnbu-ispace-cli.git
# 如需 MCP Server 模式：
# uv tool install "bnbu-ispace-cli[mcp] @ git+https://github.com/ethanmonroe/bnbu-ispace-cli.git"
```

也可以把下面这段话直接发给你的 AI Agent / Grok Bot：

> 请帮我安装 https://github.com/ethanmonroe/bnbu-ispace-cli ，安装 `ispace` 命令，并在 Linux VPS 上用 `./install.sh --setup-cron` 配好每 30 分钟一次的 `ispace keepalive --quiet` 保活定时任务。阅读仓库里的 `AGENT_GUIDE.md` 了解全部子命令和退出码约定。

### 方式 2：美国 VPS 零 `pip` 极简部署（核心 iSpace + 30 分钟自动保活）

```bash
git clone https://github.com/ethanmonroe/bnbu-ispace-cli.git ~/ispace-cli
cd ~/ispace-cli
./install.sh --setup-cron
# 如需掉线时推 Discord / Slack / Bot Webhook 提醒：
# ./install.sh --setup-cron --webhook "https://your-webhook-url"
```

---

## 认证配置（二选一）

### 方式 A：钥匙串存密码 + 掉线自动重登（最省心）

```bash
ispace login
```

运行后会验证登录、获取 `MoodleSession`、自动生成永久 `.ics` 兜底链接，并把账号密码安全存入本机系统钥匙串（无头 Linux VPS 可改设环境变量 `ISPACE_USERNAME` 与 `ISPACE_PASSWORD`）。之后只要被踢下线或超时，任意命令都会自动静默重登一次续上会话；若改了密码导致失败，会立即触发防锁号熔断并停手，重新跑一次 `ispace login` 即可解除。

### 方式 B：零密码 Cookie 推送（Mac → 本机 / 美国 VPS）

1. 在浏览器正常登录 `https://ispace.bnbu.edu.cn/`（BNBU SSO 或企微扫码）。
2. 按 `Cmd+Option+I` 打开开发者工具 → **Application** → **Cookies** → `https://ispace.bnbu.edu.cn`，复制 `MoodleSession` 的 Value（或者在 **Network** 里右键任意 iSpace 请求选 **Copy as cURL**）。
3. 在 Mac 终端跑一条命令（不进 shell 历史、绝不碰密码）：

```bash
# 写入本机并顺手生成永久只读 .ics 兜底链接
./push-auth-from-mac.sh --clipboard --local --gen-ical

# 直接通过 SSH stdin 管道推送到美国 VPS
./push-auth-from-mac.sh --clipboard --ssh user@your-us-vps --gen-ical
```

---

## 常用命令速查

所有命令默认输出紧凑 Markdown（省 Token），加 `--json`（放子命令前后均可）输出严格 JSON，加 `--no-cache` 跳过本地缓存。

```bash
# 状态与保活
ispace status                                  # 登录状态、剩余秒数、熔断标志、iCal 状态
ispace keepalive [--webhook URL] [--quiet]     # 心跳续期（cron 每 30 分钟执行）

# iSpace 课程、DDL 与资料
ispace courses [--all]                         # 已选课程（别名: list-courses）
ispace ddl [--days 14] [--overdue] [--source auto|ajax|ical]  # DDL（别名: upcoming-deadlines）
ispace course <course_id> [--type assign|folder|resource|page|forum|quiz]
ispace assignments [--course <id>] [--detailed]
ispace assign <cmid>                           # 作业要求、截止时间、提交状态与成绩
ispace page <cmid>                             # 课程说明页纯文本
ispace folder <cmid>                           # 文件夹文件清单与 ZIP 入口
ispace forum <cmid> [--limit 10]               # 单个论坛讨论列表
ispace discussion <discussion_id>              # 读取单条公告/帖子正文
ispace announcements [--course <id>] [--body]  # 跨所有课程拉取最新公告
ispace course-text [--course <id>]             # 提取课程页面标签与说明页正文
ispace notifications [--unread] [--limit 10]   # 站内通知
ispace search-text [关键词...] [--pages]        # 跨课全文检索（不填关键词默认搜考试/期中/期末/exam/quiz）
ispace download <url_or_cmid> -o <dir>         # 下载课件或文件夹 ZIP

# SQLite 增量新通知与守护
ispace new-notices [--no-mark-seen] [--mail-from @bnbu.edu.cn]
ispace mark-notices-seen
ispace watch --interval 30 --deadlines 24 --mail-from @bnbu.edu.cn

# 学校邮箱（腾讯企业邮 ActiveSync HTTPS，独立密码/客户端专用密码）
# 无钥匙串的 Linux VPS 可用环境变量 EXMAIL_USER / EXMAIL_PASSWORD
ispace mail login
ispace mail sync [--full]
ispace mail list --limit 10
ispace mail search 期中
ispace mail read "<folder_id>:<item_id>"
ispace mail send --to someone@bnbu.edu.cn --subject "主题" --body "正文" [--confirm]

# MIS & OA（可选，仅在使用以下命令时需要 SSO 账号密码或 ISPACE_USERNAME / ISPACE_PASSWORD）
ispace sso-login
ispace mis-timetable
ispace mis-grades
ispace mis-evaluations
ispace leave-list
ispace leave-detail <request_id>
```

---

## English

A pure-HTTP CLI (and optional MCP server) for **BNBU iSpace**, **BNBU School Mail (Tencent Exmail over ActiveSync)**, **MIS**, and **OA Portal**, designed for AI Agents (such as Grok Bot) running 24/7 on a headless Linux VPS.

Because ITSC restricted Moodle's `moodle_mobile_app` service to an admin allowlist, `bnbu-ispace-cli` uses Moodle 4.1's native web AJAX endpoints (`lib/ajax/service.php`) with `MoodleSession` cookies, `core_session_touch` 30-minute keepalive, a strict circuit breaker (exit code `2` on expiry), local TTL caching + 400ms request pacing, and an automatic permanent `.ics` calendar fallback for deadlines — **requiring zero password storage and zero browser automation on the VPS**.

See [AGENT_GUIDE.md](AGENT_GUIDE.md) for the concise tool specification ready to paste into your AI Agent's system prompt.

### Tests

```bash
python3 -m unittest discover -s tests -v
```

### License

MIT (see [LICENSE](LICENSE)). Portions adapted from [genshinkleenahida/bnbu-portal-mcp](https://github.com/genshinkleenahida/bnbu-portal-mcp) under the MIT License.
