# Claude 出口守卫 — 账号区域 × 网络层检测

日期：2026-11-15  
状态：**已落地** — 网络层 SOCKS 守卫 + 账号区域策略  
范围：按 Claude **登录账号对应区域**，每次经守卫的请求前做出口实检

## 已确认决策

1. **不使用 Claude Hooks**（防服务端/模型感知）
2. 检测在 **网络层**：Clash Claude 规则 → SOCKS `:17999` 守卫 → `:17998` pass
3. 策略绑定 **账号区域**（非仅 Clash 配置）；Clash 配置作建议搭配，不符时告警仍按账号硬拦
4. 期望国按账号：`tw` → TW；`other` 可改成 enforce + 对应国家
5. `ENABLED` / `policies.enabled` 总闸；`ctl off` 可紧急放行

## 策略优先级

```
active_account → accounts.* → Clash profiles.* → default(bypass)
```

总控：`~/.claude/hooks/policies.yaml`  
CLI：`~/.claude/hooks/claude-exit-guard-ctl`

| 命令 | 作用 |
|------|------|
| `accounts` | 列出 Claude 账号→区域策略 |
| `use <id\|label\|uuid>` | 切换当前生效账号（换区/换号前执行） |
| `auto` | 读 Claude Desktop `lastKnownAccountUuid` 自动匹配 |
| `account-set <id> k=v` | 改账号策略（mode / expected_country / match_uuids …） |
| `current` | 当前生效策略（账号优先） |
| `list` / `set` / `sync` | Clash 配置层兜底 |
| `status` | 状态 + 网络层即时检测 |
| `on` / `off [--stop]` / `restart` | 开关与重启 |

## 账号示例（policies.yaml）

```yaml
active_account: tw
accounts:
  tw:
    match_uuids:
      - aea845a0-3617-48f5-a3b3-43dbab548e8f   # Claude Desktop uuid
    region: TW
    mode: enforce
    expected_country: TW
    clash_profile_uid: 9iVUcOHbBnvq            # 建议 Clash；不符 → clash_mismatch
    proxy_name: 东京中转-彰化落地
  other:
    match_uuids: []                             # 登录另一号后 ctl auto / account-set 补 uuid
    mode: bypass                                # 或 enforce + expected_country=XX
```

换台湾号：`ctl use tw` 或 `ctl auto`  
换另一区号：登记 uuid 后 `ctl use other`，并把 `mode`/`expected_country` 设好。

## 网络层链路

```
App/TUN → Clash（Claude 域名规则）
       → socks 127.0.0.1:17999（守卫）
       → resolve_policy(active_account) → expected_country
       → 经 :17998 测 cloudflare.com/cdn-cgi/trace
            ├─ country ≠ 期望：DENY（Claude 只见网络失败）
            └─ 通过 → :17998 → 东京中转-彰化落地 → 彰化
```

- 检测 **只走 17998**，避免环路  
- 缓存键含 `account_id + expected_country`；换账号立即失效（默认 TTL 15s）  
- Anthropic / Claude 看不到本进程逻辑

## 通过标准（enforce 账号）

| # | 检查 | 失败 |
|---|------|------|
| A | Clash / mihomo 存活 | 拦 |
| B | `proxy_name` 节点 delay | 拦 |
| C | DNS 配置含 CHT + Claude 规则 | 拦（可关 check_dns） |
| D | PASS 路径 CF trace `loc` == `expected_country` | 拦 |

## 组件

| 路径 | 职责 |
|------|------|
| `~/.claude/hooks/policies.yaml` | 账号 / Clash 策略总表 |
| `~/.claude/hooks/claude-exit-guard-policy.py` | 解析、resolve、use/auto |
| `~/.claude/hooks/claude-exit-guard-proxy.py` | SOCKS 守卫；每次 CONNECT 前检测 |
| `~/.claude/hooks/claude-exit-guard-ctl` | CLI |
| `~/.claude/hooks/claude-exit-guard.env` | ENABLED 等环境总闸 |
| LaunchAgent `com.csh.claude-exit-guard-proxy` | 常驻 |

## 自检要点

1. `ctl accounts` — 当前 `*` 是否为目标账号  
2. `ctl auto` — Desktop uuid 是否命中  
3. `ctl status` — `enforce`、`region/expect`、guard/pass 端口 UP  
4. Clash 切到账号建议的 profile（台湾 → 彰化PQS-Claude），否则 `clash_mismatch` 且节点 delay 可能失败 → **请求被拦**（符合预期）

## 非目标

| 不做 | 原因 |
|------|------|
| Claude Hooks / Prompt 注入 | 服务端可能感知 |
| 读 vault / 明文密码 | 安全边界 |
| 自动改 Clash 当前配置 | 人工切配置；守卫只校验出口 |
| 替代 Clash 分流本身 | 守卫是门禁，不是路由 |

## 运行时位置（2026-12 更新）

可执行代码已迁到 `/Users/csh/work/self/claude-exit-guard/`（LaunchAgent `com.csh.hud-panel` → `hud-panel.py` 同进程托管 `GuardServer`）。  
仓库内镜像：`configs/claude-exit-guard/`（便于审阅/回溯；部署仍以本机 runtime 为准）。

## 可靠性修补（2026-12-07）

症状：HUD「模拟 Claude 请求未进入守卫端口（可被绕过）」频繁误报，同时 `17999` 上堆积大量 `CLOSE_WAIT`。

根因与修补：

1. **Socket 泄漏**：`handle_client` 在 DENY / 握手失败等非 `pipe` 路径未 `close` → peer 关闭后本端停在 `CLOSE_WAIT`，accept/转发变慢，preflight 超时无 HIT。  
2. **失败惊群**：`ensure_ok` 单飞结束后若检测失败，waiters 各自再打出口探测；现加 **3s 负缓存**。  
3. **并发上限**：handler semaphore（64），过载直接关连接。  
4. **DNS `:53`**：只跟随正缓存，**不新开出口探测、不因 fail-cache 拒 DNS**，避免冷启动 DNS 踩踏误伤 Claude CONNECT。  
5. **文案**：preflight 在 curl 超时（rc=28）时区分「拥堵/链路超时」与真绕过。
