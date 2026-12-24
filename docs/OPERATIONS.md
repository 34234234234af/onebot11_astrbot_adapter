# 运维手册（<ADAPTER_HOST>）

## 1. 组件与职责

| 组件 | 位置 | 作用 | 自愈方式 |
|---|---|---|---|
| `napcat` 容器 | 47 | Xvfb + 官方 Linux QQ + NapCat 注入（有头） | `restart=always` |
| `onebot-adapter` 服务 | 47 | OneBot V11 适配器网关 | systemd `Restart=always`，3 秒重启，内存上限 160MB |
| `onebot-console` 服务 | 47 | Desiderium 控制台（6099，密码层） | systemd `Restart=always`，内存上限 128MB |
| AstrBot | 124 | 业务层（LLM/插件/数据库） | 容器 `unless-stopped` |

启动顺序：NapCat 容器先起（Xvfb → QQ → 注入）→ 网关 → 网关自动连 AstrBot。
网关不依赖顺序：AstrBot 没起时它会指数退避重连，起来后自动连上并补发缓冲事件。

## 2. 一条命令看全状态

```bash
onebot-status          # = /opt/onebot-adapter/ops/status.sh
```

输出包含：系统内存、容器状态与内存、有头进程、网关服务、链路、事件/调用统计、最近日志。

## 3. 启停

```bash
onebot-up              # 拉起容器(若停)+验证有头+启动网关（幂等）
systemctl restart onebot-adapter    # 只重启网关，不影响 QQ 登录
systemctl stop onebot-adapter       # 停止网关（AstrBot 会认为协议端离线）
docker restart napcat               # 重启协议端（可能触发 QQ 重新登录，慎用）
```

### 在线改参数（推荐）

控制台 →「参数设置（适配器）」→ 修改 → **保存并重启网关**。

- 保存前自动备份到 `/etc/onebot-adapter/adapter.json.bak`（权限 0600）
- 重启后等待 upstream 连上；25 秒内没连上会自动**回滚配置并重启**
- 只开放白名单字段，Token 留空表示不修改

## 4. 日志

```bash
journalctl -u onebot-adapter -f                 # 网关实时日志
journalctl -u onebot-adapter --since "10 min ago" -p warning
tail -f /var/log/onebot-adapter/adapter.log      # 滚动日志（5MB×3）
docker logs -f napcat                            # 协议端日志（warn 级）
```

## 5. 状态文件字段（`/run/onebot-adapter/status.json`）

| 字段 | 含义 | 正常值 |
|---|---|---|
| `upstream.connected` | 是否连上 AstrBot | `true` |
| `downstream.connected` | NapCat 是否连上 | `true` |
| `health.state` | 守护探测结论 | `online` |
| `stats.event_types` | 事件类型计数 | 有 `message:group` / `message:private` |
| `stats.action_results` | API 调用结果（action:status） | 若为空属正常（部分实现回包不带字符串 echo）；**用 `recent_actions` + `message_sent` 判断发送** |
| `stats.dropped` | 队列满丢弃 | 0 |
| `stats.events_deduped` | 去重命中 | 少量正常 |
| `buffer` | 当前缓冲事件 | 平时 0 |

## 6. 故障处理矩阵

| 现象 | 原因 | 处理 |
|---|---|---|
| `upstream.connected=false` | AstrBot 平台未启用 / 6199 未监听 / token 不一致 | 检查 AstrBot 平台主平台是否 enable；核对 `upstream.token` |
| `downstream.connected=false` | NapCat 未登录 / OneBot 客户端 URL 错 / token 错 | `onebot-status` 看容器与 QQ；核对 NapCat 反向 WS 地址 `ws://127.0.0.1:6700/ws` |
| `health.state=login_lost` | QQ 掉登录 | 控制台（6099）→「登录二维码」按钮扫码（原生 WebUI 仅本机 6098） |
| `action_results` 出现 `failed` | 发送失败（禁言/风控/网络） | 看 AstrBot 日志与 NapCat 日志 |
| 事件不增长 | 群/私聊无新消息 | `event_types` 只有 meta_event 说明没有消息流量 |
| 网关反复重启 | 端口占用 / 配置错误 | `journalctl` 看退出原因；`--check` 校验配置 |
| 容器内存持续上涨 | QQ/NapCat 泄漏 | 容器已有 1200MB cgroup 上限；`health.backend_rss_mb` 会持续记录，默认只告警（`restart_on_memory` 可开） |

## 7. 回滚（改回 NapCat 直连 AstrBot）

```bash
# 1) 先挂维护标记并停网关，避免守护在回滚过程中把容器又拉起来
touch /run/onebot-adapter/maintenance
systemctl stop onebot-adapter

# 2) 从备份恢复 NapCat 配置（原 URL/原 token 都在里面）
ls /root/onebot-adapter-backup-*
cp -a /root/onebot-adapter-backup-<stamp>/napcat-config/. /home/server/napcat/config/
docker restart napcat

# 3) 停用网关与控制台，清理维护标记
systemctl disable --now onebot-adapter onebot-console
rm -f /run/onebot-adapter/maintenance

# 4) 旧容器确认不再需要后再删（它已是 restart=no，不会自动复活）
docker rm -f napcat-old
```

备份里的 `onebot11_<BOT_QQ>.json` 指向原来的 `ws://<ASTRBOT_HOST>:6199/ws`。
注意：回滚会把 AstrBot 平台 token 也恢复成备份里的旧值；若之前已经轮换过 token，
需要同时把 AstrBot 平台的 `ws_reverse_token` 改回备份值。

## 8. 内存基线（实测）

| 组件 | 内存 |
|---|---|
| `napcat` 容器（Xvfb + QQ + NapCat） | 约 300–560MB，**cgroup 上限 1200MB / swap 1600MB**（超限只杀容器，不拖垮整机） |
| `onebot-adapter` | **15–25MB**（systemd `MemoryCurrent` 实测） |
| `onebot-console` | 约 **20MB** |
| 系统 | 1.6GB 物理 + 4G swap；可用约 900MB |

## 9. 安全

- `downstream` 只监听 `127.0.0.1:6700`，不对外网开放。
- NapCat 原生 WebUI 已收紧到 `127.0.0.1:6098`（不再公网暴露）；公网入口 `6099` 是带密码层的控制台。
- 控制台使用 PBKDF2 密码哈希 + 签名 Cookie，不会把 NapCat token 发送给浏览器。
- 凭据只在本地 `ops/servers.json` 与部署机的密钥文件中，**不要提交到任何仓库**。
- 控制台改配置走「字段白名单 + 校验 + 备份 + 健康检查回滚」，不会写入任意内容；
  管理口令 600k 次 PBKDF2；改密会轮换会话签名密钥（旧 Cookie 全部失效）。

## 10. 已知限制

- 重启 `napcat` 容器已实测**快速登录免扫码**（`qq -q <uin>`）；「内存/离线自动重启」仍默认关闭，
  只告警，避免自动重启造成意外。
- 网关不做消息内容改写；AstrBot 侧必须使用 array 消息格式（NapCat 已配置）。
- `action_results` 依赖回包里的 **字符串** `echo`；若 AstrBot 侧 echo 为非字符串则统计为空（不影响转发），
  判断发送成功请用 `recent_actions` 与 `message_sent` 计数。
- **重启免扫码**：容器已注入 `ACCOUNT=<BOT_QQ>`（`qq -q` 快速登录），实测重启后直接登录无需扫码。
  旧容器 `napcat-old` 保留用于回滚，确认稳定后可 `docker rm napcat-old`。

## 11. 掉线恢复（QQ 掉登录）

### 症状

- 控制台顶部出现红色横幅「QQ 已掉线，请重新扫码登录」
- 网关 `health.state = login_lost`、`backend_online = false`
- `GetQQLoginInfo` 返回 `online:false`；NapCat 日志出现 `网络连接异常 (1006514)`
- 可能出现「QQ Is Logined」但 `online:false` 的僵死状态（进程在、连接死）

### 原因

腾讯侧要求重新验证（登录态失效）。`-q` 快速登录此时也会失败，提示
「你的用户身份已失效，为保证账号安全，请你重新登录」，**只能扫码**。

### 处理（约 2 分钟）

1. 控制台 → 点「**登录二维码**」（或红色横幅里的「扫码登录」）→ 用手机 QQ 扫码
2. 若二维码过期：重启容器可生成新码（`docker restart napcat`，等 ~70 秒）
3. 扫码后自动恢复：NapCat 重连网关 → `downstream=true` → `health=online`

### 本次记录（2026-12-24）

- 02:59 最后一条消息；08:32 起 `1006514 网络连接异常`；10:13 后完全僵死；10:32 人工发现
- 10:33 重启容器 → 快速登录失败（身份失效）→ 出二维码 → 用户扫码
- 10:37 恢复：`online:true`、`up/down=true`、`health=online`
- 恢复后容器内存 263MB（重启前 637MB）

### 备注

- 本次掉线前已连续运行 **10 天**（心跳 3 万次、消息 2.4 万条）。
- 控制台「登录二维码」已修复：NapCat 4.18 返回的是二维码**链接**，后端用
  `qrcode`+`Pillow` 现场渲染成 PNG（依赖：`python3-qrcode python3-pil`）。
- 自动恢复/定期续期见下节；目前**没有主动通知**（企微/钉钉 webhook 可后续扩展）。

## 12. 掉线自动恢复与定期续期

> 腾讯的服务端鉴权无法「跳过」，但可以在凭证失效前主动重连，或在掉线后尽早尝试快速登录。

### 12.1 掉线自动恢复（默认开启）

网关每 30s 探测 `get_status`；当 `health=login_lost`（QQ 在线但连接死）持续达到阈值时，
自动重启容器一次，让 `qq -q <uin>` 尝试快速登录：

| 参数 | 默认 | 说明 |
|---|---|---|
| `supervisor.auto_recover` | `true` | 是否开启 |
| `supervisor.auto_recover_after_sec` | `300` | 掉线持续多少秒后触发 |
| `supervisor.auto_recover_cooldown_sec` | `3600` | 两次尝试的最小间隔 |
| `supervisor.auto_recover_max_per_day` | `2` | 每天最多尝试次数（跨重启持久化） |

行为：

- 成功：容器重启 → `-q` 快速登录 → 网关自动重连 → `health=online`，无需扫码。
- 失败（凭证已失效）：仍会出二维码，控制台顶部红色横幅提示；**当天不再反复重启**。
- 维护标记 `/run/onebot-adapter/maintenance` 存在时不会触发。
- 每日计数持久化在 `/var/lib/onebot-adapter/state.json`。

### 12.2 定期续期（默认关闭）

可选「预防性重登」：每 N 天在低峰时段主动重启一次，刷新会话（应对登录凭证自然到期）。

| 参数 | 默认 | 说明 |
|---|---|---|
| `supervisor.periodic_relogin_days` | `0`（关闭） | 间隔天数，如 `5` |
| `supervisor.periodic_relogin_hour` | `4` | 低峰小时（0-23） |

调度规则：**首次启用后在最近的下一个低峰小时执行**，之后每 N 天一次；
下次执行时间记录在 `/var/lib/onebot-adapter/state.json` 的 `periodic_due`，
控制台 `health.next_periodic_relogin_in_h` 可看到倒计时。

**注意**：该功能是否真能延长腾讯侧凭证有效期无法保证；且每次重启是一次「重新登录」事件，
频率过高可能增加风控概率。建议间隔 ≥ 3–5 天，且仅在自动恢复无法避免掉线时启用。

### 12.3 在控制台调整

控制台 →「参数设置（适配器）」→ 守护分组里直接改上述字段 →「保存并重启网关」。
