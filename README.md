# AstrBot OneBot V11 适配器（有头 · 高稳定 · 低占用）

为 **AstrBot v4.29.1** 提供的 OneBot V11 接入层，面向「2GB 内存、Debian/Windows、
需要真实 QQ 图形界面（有头）」的部署场景。已在 `<ADAPTER_HOST>`（Debian 12 / 2 vCPU /
1.6GB 可用内存 + 4G swap）实机上线运行。

> 公开仓库中主机地址用 `<ADAPTER_HOST>` / `<ASTRBOT_HOST>` 代替，机器人 QQ 用 `<BOT_QQ>` 代替；真实值见本地 `ops/servers.json`、`ops/adapter.server.json` 与 `console/local.json`（均未入库）。

> 仓库：https://github.com/34234234234af/onebot11_astrbot_adapter ｜ DSH 子代理插件（独立仓库）：https://github.com/34234234234af/astrbot_plugin_dsh_agent

---

## 1. 这是什么

```
┌────────────────────── <ADAPTER_HOST>（2GB 服务器，只跑协议层）──────────────────────┐
│                                                                                   │
│   Xvfb :1 ── 官方 Linux QQ（Electron，GUI 真实渲染）── NapCat 注入                 │
│                                    │                                              │
│                                    │ 反向 WebSocket（127.0.0.1:6700）              │
│                                    ▼                                              │
│                      onebot-adapter（本项目，常驻约 24MB）                          │
│                         ├─ 双 WS 腿：下游收 NapCat，上游连 AstrBot                  │
│                         ├─ 事件去重 / 断线缓冲 / 心跳看门狗                          │
│                         └─ 容器守护：内存上限、离线重启、冷却与预算                   │
└────────────────────────────────────┬──────────────────────────────────────────────┘
                                     │ OneBot V11 反向 WS（ws://<ASTRBOT_HOST>:6199/ws）
                                     ▼
┌──────────────────── <ASTRBOT_HOST>（AstrBot 主机）────────────────────┐
│  AstrBot v4.29.1 · 平台 aiocqhttp（WS Server，6199）· 插件与数据库         │
└───────────────────────────────────────────────────────────────────────┘
```

本项目**不重写 QQ 协议**。QQ 登录、NTQQ 注入由社区存档的 NapCat 承载；
本项目负责「让这条链路比直连更稳、更省、更不容易被打断」：

| 能力 | 直连 NapCat → AstrBot | 本适配器接入后 |
|---|---|---|
| 连接稳定性 | 任一端抖动即整条断开 | 双段独立，各自重连，互不惊动 |
| 断线消息 | 丢失 | 上游断开时缓冲（默认 256 条 / 60 秒），恢复后补发 |
| 重复上报告 | 可能重复触发 AI 回复 | 8 秒窗口去重 |
| AstrBot 卡顿 | 阻塞协议端 | 发送队列背压 + 有界丢弃 |
| 协议端崩溃 | 人工处理 | 容器守护自动拉起（冷却 15 分钟、每小时最多 3 次） |
| 协议端内存泄漏 | 容器有 **1200MB cgroup 上限**（不允许拖垮整机） | RSS 持续超阈值写入 `health` 并在控制台展示；`restart_on_memory` 默认关闭（重启可能触发扫码，只告警） |
| 资源占用 | — | 网关自身约 **24MB** |

## 2. 目录结构

```
adapter/
  onebot_adapter/          # 适配器网关（Python 3.10+，仅依赖 websockets）
    gateway.py             # 双 WS 腿、转发、去重、缓冲、看门狗
    supervisor.py          # 容器/内存/登录健康守护
    config.py              # 配置加载与校验
    __main__.py            # CLI：运行 / --check / --status
  tests/test_gateway.py    # 8 个场景/单元测试（真 socket + 内存单位解析）
  adapter.example.json     # 配置样例
ops/
  servers.json             # 部署机凭据（本地，勿外传）
  rsh.js / upload.js / download.js   # 远程运维工具
  install_linux.sh         # Linux 一键安装（新机器）
  deploy1.sh / deploy2.sh  # 本次部署的两步（依赖安装 / NapCat 切换与加固）
windows/
  install.ps1              # Windows 10/11 安装
  start-headed.ps1         # Windows 有头启动（真实桌面 QQ）
```

## 3. Linux 部署（新机器一键）

前提：Debian/Ubuntu、root、已安装 Docker（复用 NapCat 容器承载 QQ）。

```bash
# 本地执行：上传代码 + 配置
node ops/upload.js <alias> adapter/onebot_adapter /opt/onebot-adapter/onebot_adapter
node ops/upload.js <alias> ops/adapter.server.json /etc/onebot-adapter/adapter.json

# 远端执行：装依赖、注册 systemd、启动
node ops/rsh.js <alias> --script ops/install_linux.sh
```

随后把 NapCat 的 OneBot 反向 WS 客户端指向 `ws://127.0.0.1:6700/ws`（token 必须与
`adapter.json` 的 `downstream.token` 一致），重启 NapCat 容器，再在 AstrBot 中启用
aiocqhttp 平台（`ws_reverse_host=0.0.0.0`、`ws_reverse_port=6199`、
`ws_reverse_token` 与 `adapter.json` 的 `upstream.token` 一致）。

## 4. 配置说明（`/etc/onebot-adapter/adapter.json`）

| 段 | 关键项 | 说明 |
|---|---|---|
| `upstream` | `url` / `token` / `self_id` | AstrBot 的 WS Server 地址；`self_id` 填入机器人 QQ（`X-Self-ID` 头） |
| | `reconnect_min/max` | 指数退避重连（默认 1s → 30s，带抖动） |
| `downstream` | `host` / `port` / `path` / `token` | 给 NapCat 连的监听地址（默认仅 127.0.0.1，不外网） |
| | `heartbeat_timeout` | 下游静默超过该秒数则主动断开等待重连（默认 150s） |
| `buffer` | `max_events` / `max_age_sec` | 上游断开期间的事件缓冲上限 |
| `dedupe` | `window_sec` | 事件去重窗口 |
| `supervisor` | `container` | Docker 容器名（`napcat`）；留空则不做容器守护 |
| | `rss_limit_mb` / `rss_strikes` | 内存上限与连续命中次数 |
| | `restart_cooldown_sec` / `max_restarts_per_hour` | 重启冷却与每小时预算，防止疯狂重启导致风控 |
| `log` | `level` / `file` | 日志等级与滚动文件（默认 5MB × 3） |
| `status_file` | `/run/onebot-adapter/status.json` | 运行时状态快照，供 `--status` 读取 |

修改配置后：`systemctl restart onebot-adapter`（不影响 QQ 登录）。

## 5. 运维命令

```bash
onebot-status                              # 一屏看全状态（推荐）
onebot-up                                  # 拉起有头运行时 + 网关（幂等）
systemctl status onebot-adapter            # 服务状态
journalctl -u onebot-adapter -f            # 实时日志
python3 -m onebot_adapter --config /etc/onebot-adapter/adapter.json --status
python3 -m onebot_adapter --config /etc/onebot-adapter/adapter.json --check
```

`status.json` 关键字段：

- `upstream.connected`：是否连上 AstrBot
- `downstream.connected`：NapCat 是否连上
- `buffer`：当前缓冲事件数
- `stats.event_types`：事件类型计数（判断是否真有消息流量）
- `stats.actions_in / responses_in`：AstrBot 的 API 调用与回包数
- `stats.dropped / events_deduped`：丢弃/去重计数
- `health.state`：`online` / `login_lost` / `probe_failed` / `backend_offline`
- `recent_actions`：最近的 AstrBot → NapCat API 调用（可用于确认 `send_group_msg` 是否在发）
- `health`：含 `auto_recover` / `login_lost_sec` / `next_periodic_relogin_in_h` 等监控字段

完整运维手册见 [docs/OPERATIONS.md](docs/OPERATIONS.md)。

## 6. 反检测措施（相对直连的增强）

1. **保持有头**：QQ 在 Xvfb 上完整渲染（`1080x760x16`），保留渲染/GPU 进程，避免无头特征。
2. **NapCat bypass 六项全开**：`hook/window/module/process/container/js`（账号级配置
   `napcat_<uin>.json`，本次已从 `false` 改为 `true`）。
3. **日志降噪**：`consoleLogLevel=warn`、`fileLog=false`，减少异常 I/O 与日志特征。
4. **只在本机暴露**：网关下游只监听 `127.0.0.1:6700`；协议端不再跨公网直连 AstrBot。
5. **减少重连次数**：网关让协议端与 AstrBot 解耦，AstrBot 侧抖动不再引发 QQ 重登。
6. **重启节流**：容器重启有冷却与小时预算，避免"反复掉线重登"这种最像脚本的行为。
7. **不主动高频调用**：网关只在守护探测时调用 `get_status`，不做任何主动业务行为。

> 说明：以上只能降低风险，不能保证不被检测；非官方协议端本身违反 QQ 用户协议，风险自担。

## 7. Windows 10/11 部署

Windows 上"有头"就是**真实桌面上的官方 QQ 窗口**，无需 Xvfb：

```powershell
# 1) 安装官方 Windows QQ（9.9.x，需与 NapCat 存档版本匹配）
# 2) 解压 NapCat.Shell 存档，确认 launcher.bat 能拉起 QQ
# 3) 安装 Python 3.10+ 与 websockets，运行网关
pip install websockets==10.4
python -m onebot_adapter --config .\adapter.json
```

`windows/install.ps1` 会检测 QQ/NapCat/Python、写配置、注册开机自启计划任务；
`windows/start-headed.ps1` 负责按顺序拉起 QQ（有头）→ NapCat → 网关。

## 8. 故障排查

| 现象 | 排查 |
|---|---|
| `upstream.connected=false` | AstrBot 平台是否启用？6199 是否监听？token 是否一致（`upstream.token` vs AstrBot 平台 `ws_reverse_token`） |
| `downstream.connected=false` | NapCat 的 OneBot 客户端 URL/token 是否指向 `127.0.0.1:6700/ws`；NapCat 是否已登录 |
| `responses_in` 不增长 | NapCat 未回 API，多半是登录态异常；看 `docker logs napcat` |
| `health.state=login_lost` | QQ 掉登录：用控制台（6099）里的「登录二维码」按钮扫码（原生 WebUI 只监听本机 6098） |
| 事件不进来 | 看 `stats.event_types`；只有 `meta_event` 说明没有消息流量 |
| AstrBot 报 `retcode 1404` | 网关在协议端离线时快速失败，属预期行为 |

## 9. 回滚

本次部署前已备份 NapCat 配置：

```bash
ls /root/onebot-adapter-backup-*
cp -a /root/onebot-adapter-backup-<stamp>/napcat-config/. /home/server/napcat/config/
docker restart napcat
```

并把 NapCat 客户端 URL 改回 `ws://<ASTRBOT_HOST>:6199/ws`（原值在备份文件里）。

## 10. 已知限制

- NapCat 上游已于 2026-11 停止维护并清空 Release，当前使用社区存档；**QQ 客户端版本不能升级**
  （NapCat v4.18.x 支持 Linux QQ ≤ 3.2.34）。
- Linux QQ 本质是 Electron，**不存在真正无头**；"有头"在本机即"GUI 渲染到 Xvfb"。
- 若 QQ 登录态失效（例如容器重启后触发安全验证），仍需人工扫码一次。
- 网关不做消息内容改写，AstrBot 需要 `message.format=array`（NapCat 已配置）。

## 11. Desiderium 控制台（自建界面）

名称取自「眷恋曦」的拉丁文 **Desiderium Aurorae**（对晨曦的眷恋），界面主标为 **Desiderium**。

原生 NapCat WebUI 已退到 **仅本机** `127.0.0.1:6098`，对外入口 `6099` 由本项目自带控制台接管。

| 项 | 值 |
|---|---|
| 地址 | `http://<ADAPTER_HOST>:6099/` |
| 密码 | 初始化时生成（部署输出），可用 `--set-password` 修改 |
| 主题 | 亮色（小洛图一）/ 暗色（小洛图二），右上角切换，浏览器记忆 |
| 功能 | 链路状态、事件/API 统计、内存、**消息流（QQ 对话收发）**、**反检测状态**、**参数设置（在线改 adapter.json）**、最近调用、实时日志、重启网关、登录二维码/登录态 |

```bash
# 改密码（不影响其他配置）
python3 /opt/onebot-console/server.py --config /etc/onebot-console/console.json --set-password '新密码'
systemctl restart onebot-console
```

控制台特性：

- 标准库实现，常驻约 **20MB**，无第三方依赖；
- PBKDF2-SHA256 密码哈希（600k 迭代）+ 签名 Cookie（HttpOnly / SameSite=Strict），每 IP 失败 8 次锁 10 分钟；
- **不信任 `X-Forwarded-For`**（直连公网时该头可伪造，只在配置 `trust_forwarded_for=true` 的代理后才采信）；
- 响应带 CSP、`X-Frame-Options: DENY`；连接有 15s 超时、并发 worker 上限 32、accept backlog 64；
- 改密码会**同时轮换会话签名密钥**，所有旧 Cookie 立即失效；
- 所有操作走本机接口，NapCat token 不出服务器；
- 二维码功能通过本机 `6098` 代理，QQ 已在线时直接显示账号状态。
- QQ 掉线时页面顶部会显示红色横幅，点击「扫码登录」即可；NapCat 4.18 返回的是二维码链接，
  控制台用 `qrcode`+`Pillow` 现场渲染（服务器需安装 `python3-qrcode python3-pil`）。
- 背景图已压成 **webp（约 80/91KB，原 PNG 各 1.3MB）**，静态资源缓存 7 天。

### 消息流

网关在内存中保留最近 **120 条**消息事件（收 + 发），控制台滚动展示最近 60 条：
时间、群/私聊、发送者、正文（图片/表情/引用等以 `[图片]`、`[引用]` 标记）、发出消息左侧高亮。
正文截断到 300 字符，不会落盘。

### 反检测状态

每 30 秒探测一次，逐项展示 ✅/⚠️：

- NapCat bypass 六项（账号级配置）
- 容器痕迹 `/.dockerenv`
- 主机名是否含容器特征
- `/proc/1/cmdline`（entrypoint 伪造结果）
- 有头显示（Xvfb 进程数）
- QQ 完整客户端与启动参数（含 `-q` 快速登录）
- 容器网络模式

> 当前实机结果 **7/8**：`/proc/1/cmdline` 仍显示 `bash entrypoint.sh`（entrypoint 的
> `mount --bind` 在非特权容器里可能失效），属已知项，如实展示不掩盖。

### 端口分配

| 端口 | 用途 | 暴露范围 |
|---|---|---|
| `6099` | Desiderium 控制台 | 公网（防火墙已放行） |
| `6098` | NapCat 原生 WebUI | 仅 `127.0.0.1` |
| `6700` | 适配器网关（NapCat 连入） | 仅 `127.0.0.1` |
| `6199` | AstrBot aiocqhttp（远端 124） | 由 AstrBot 侧管理 |

### 快速登录（重启免扫码）

容器重建时已注入 `ACCOUNT=<BOT_QQ>`，NapCat 以 `qq -q <uin>` 启动，实测重启后
**直接快速登录、无二维码**。若将来仍要求扫码，在控制台点「登录二维码」用手机 QQ 扫即可。

### 参数设置（在线改配置，不用 SSH）

控制台底部「参数设置（适配器）」面板可直接编辑 `adapter.json` 的白名单字段：

- 上游：地址、Token（留空=不修改）、机器人 QQ、重连最小/最大间隔
- 下游：端口、Token（留空=不修改）、心跳超时
- 缓冲/去重：缓冲条数、去重窗口
- 守护：间隔、内存告警阈值、内存超限自动重启、离线自动重启
- 掉线恢复：自动恢复开关/等待秒数/每日次数、定期续期（天/时段）
- DSH 子代理（独立仓库 `astrbot_plugin_dsh_agent`）：管理员可通过主模型自动调用或 /agent 让本机
  DeepSeek Harness 子代理操作 AstrBot（见 https://github.com/34234234234af/astrbot_plugin_dsh_agent ）
- 日志级别

两个按钮：

| 按钮 | 行为 |
|---|---|
| **保存** | 校验后写入（自动备份 `adapter.json.bak`，权限 0600），下次重启生效 |
| **保存并重启网关** | 保存 → `systemctl restart` → **等 upstream 真正连上**（最长 25s）；失败自动回滚到上一版并重启 |

安全约束：只接受白名单字段；Token 不会回传明文（界面上显示「已设置」）；非法值（如端口 99999）
在写入前被拒绝；重启会短暂断开 3–6 秒。
