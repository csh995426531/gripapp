# Claude 出口守卫 — 轻量菜单栏面板

日期：2026-11-16  
状态：已落地（轻量菜单栏 + 一体守卫）  
范围：菜单栏图标 + 可钉浮窗；与 SOCKS 守卫同生命周期；展示每次 Claude 经守卫请求的出口 IP / 拦截原因

## 已确认决策

1. **轻量实现**：Python + rumps/PyObjC，不单独做 Swift App  
2. **一体生命周期**：菜单栏程序打开即启动守卫；退出即停止守卫  
3. **图标**：仅状态色（绿=最近通过 / 红=刚被拦 / 灰=守卫未开）  
4. **面板**：默认点击弹出；可钉成常驻浮窗；**整体靠屏幕右侧吸边**（贴右缘，可垂直拖动调整位置，水平方向保持吸右）  
5. **拦截时**：图标变红 + **自动弹出面板**显示原因  
6. **历史**：可滚动长历史，持久化到本地 JSONL  
7. **操作**：开/关守卫、测一次、钉住/取消钉住、退出；**不做**面板内切账号 / 改 Clash  
8. **隐私**：数据仅本机；不经过 Claude Hooks；不上传

## 架构

```
登录 LaunchAgent
      │
      ▼
菜单栏进程 (claude-exit-guard-menubar)
      ├─ 同进程后台线程跑 SOCKS :17999（轻量；退出时关 socket）
      ├─ 尾读 cache/events.jsonl → 更新图标与面板
      └─ 按钮 → 进程内启停 / 调现有检测 / 退出

Clash 🟣 Claude → :17999 守卫 → (检测) → :17998 pass → 账号落地节点
                      │
                      └─ APPEND events.jsonl + proxy.log
```

### 组件

| 组件 | 职责 |
|------|------|
| `claude-exit-guard-proxy.py` | SOCKS 守卫；ALLOW/DENY；写 log + JSONL 事件 |
| `claude-exit-guard-menubar.py`（新） | 菜单栏 UI、浮窗、自动弹出、启停守卫 |
| `claude-exit-guard-policy.py` | 账号/区域策略（已有，不变职责） |
| `claude-exit-guard-ctl` | CLI；改为驱动菜单栏/守卫一体（on/off/restart/status） |
| LaunchAgent | **只**启动菜单栏程序（替换「单独守卫常驻」） |

### 事件文件

路径：`~/.claude/hooks/cache/events.jsonl`  

每行 JSON，字段：

| 字段 | 说明 |
|------|------|
| `ts` | Unix 时间或 ISO 本地时间 |
| `action` | `ALLOW` \| `DENY` |
| `dest` | 目标 host:port |
| `exit_ip` | 检测通过时的出口 IP（DENY 可空） |
| `country` | 出口国家码（可空） |
| `account` | 当时 active_account |
| `detail` | 通过摘要或拦截原因 |

轮转：`events.jsonl` 超过约 **2MB** 或 **5000** 行时，保留最近 **2000** 行重写；面板启动加载最近 **500** 条，并可继续向更早记录滚动（若文件中仍有）。

## 面板信息结构

**顶部**

- 当前账号标签（来自 `policies.yaml` active_account）
- 最近一次实际出口 IP + 国家
- 守卫运行状态（开/关）

**中部**

- 历史列表：`时间 | ALLOW/DENY | 出口IP或原因 | 目标`

**底部**

- 开/关守卫  
- 测一次（现有 `--check-once` / 同等逻辑，经 pass 口）  
- 钉住 / 取消钉住（钉住后仍右侧吸边）  
- 退出（停守卫并退出菜单栏）

## 启停约定

1. 用户打开菜单栏 → 自动启动守卫监听 `127.0.0.1:17999`  
2. 面板「关守卫」→ 停 SOCKS，图标变灰；菜单栏进程仍在  
3. 面板「开守卫」→ 再拉起 SOCKS  
4. 用户退出菜单栏 → 必先停守卫再退出  
5. 原 `com.csh.claude-exit-guard-proxy` LaunchAgent 改为启动菜单栏，或新 label 并 bootout 旧项，避免双开抢端口

`ctl on/off/restart/status` 与菜单栏行为对齐：不维护第二套互不相关的常驻守卫。

## 与现有账号落地的关系

| Clash 配置 | Claude 路径 | 守卫检测期望 |
|------------|-------------|--------------|
| dmit自建 | → 17999 → 17998 → VLESS-Reality-443 | `expected_ip=179.255.138.40`（US） |
| 彰化PQS-Claude | → 17999 → 17998 → 东京中转-彰化落地 | `expected_country=TW` 等 |

菜单栏只展示守卫实际判定结果；分流规则仍在 Clash。

## 非目标

- Swift / 独立 .app 商店分发  
- 面板内切换账号或 Clash profile  
- 系统通知与自动弹窗重复轰炸（以自动弹面板为主；系统通知可保留节流或弱化）  
- 远程同步、多机、账号密码展示  

## 成功标准

1. 打开菜单栏后，Claude 经 Clash 的流量会进 `17999`，历史出现 ALLOW 且 IP 正确  
2. 人为让出口不符时，出现 DENY，图标变红，面板自动弹出并显示原因，Claude 侧表现为网络失败  
3. 退出菜单栏后 `17999` 不再监听，Claude 链若仍指向守卫则会失败（符合「退出即关」）；再打开后恢复  
4. 钉住后浮窗可保持且仍右侧吸边；取消钉住后行为回到点击弹出（弹出位置同样靠右）  
