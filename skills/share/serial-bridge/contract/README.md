# 串口代理契约 v1（人工可读版）

机器可读的真相是 [contract.json](contract.json)，本页是它的摘要，给人和下一手看。
改契约先改 json，再跑校验，再同步这一页。

```bash
python3 skills/share/serial-bridge/contract/check_contract.py      # 退出码 0 才算过
```

## 一、谁调用谁

| 角色 | 能做什么 | 不能做什么 |
| --- | --- | --- |
| WSL `serial_ctl.py` | 读端口表、开/关 handle、改速率、读禁用表 | 禁/解禁（接口层面 403） |
| 人工（8766 面板，回环） | 读全部、关 handle、禁/解禁 | 直接替 WSL 开端口 |
| Windows 其他工具 | 无 | 一切 |

WSL 来源是宿主 IP（NAT 网段），不是回环，所以 `block`/`unblock` 对它天然是 403。

## 二、端点

| 方法 | 路径 | 调用方 | 作用 |
| --- | --- | --- | --- |
| GET | `/api/v1/agent/ports` | WSL、面板 | 端口全量：存在/占用/禁用 |
| POST | `/api/v1/agent/open` | WSL | 开一个 COM，返回 handle |
| POST | `/api/v1/agent/handles/{h}/close` | WSL、面板 | 关 handle（幂等） |
| POST | `/api/v1/agent/handles/{h}/baud` | WSL | 只重开该口换速率 |
| GET | `/api/v1/agent/handles` | 面板 | 当前持有表 |
| POST | `/api/v1/agent/block` | 面板（回环） | 禁用 + 关 COM |
| POST | `/api/v1/agent/unblock` | 面板（回环） | 解禁 |
| GET | `/api/v1/agent/blocked` | 面板 | 禁用表 |

所有响应带 `contract_version`，不一致时 WSL 停止开新口。包络沿用现有 8766：
`{"ok":true,"data":…}` / `{"ok":false,"error":{"code","message","detail"}}`。

## 三、错误码

| code | HTTP | 含义 | WSL 的动作 |
| --- | --- | --- | --- |
| `COM_BLOCKED` | 409 | 在禁用表 | 拆会话，状态 blocked，等轮询解除 |
| `COM_ABSENT` | 404 | 系统没这个 COM | 状态 absent，1s→5s 退避 |
| `COM_BUSY` | 409 | 被别的 handle 或进程占 | 状态 busy，2s 重试 |
| `BAD_PARAMS` | 400 | 参数非法 | 状态 error，停止重试 |
| `HANDLE_INVALID` | 404 | handle 不存在 | close 当成功，重建会话 |
| `FORBIDDEN` | 403 | 非回环调 block/unblock 或无令牌 | 终止，记告警 |
| `CONTRACT_VERSION_MISMATCH` | 409 | 版本不一致 | 停止开新口，面板告警 |
| `AGENT_DOWN` | — | WSL 本地判定 8766 不可达 | 状态 agent_down，保留 PTY，1s→5s 退避 |

## 四、端口状态机

```
idle ──want_open──> opening ──open_ok──> streaming ──want_close──> closing ──closed──> idle
  ▲                    │                    │
  │                    ├─err_COM_BLOCKED──> blocked ──blocked_cleared──┐
  │                    ├─err_COM_ABSENT───> absent  ──port_present────┤
  │                    ├─err_COM_BUSY─────> busy    ──retry_due──> opening
  │                    ├─err_other────────> error   ──manual_retry────┤
  │                    └─agent 不可达─────> agent_down ──agent_back───┘
  └────────────────── socket_lost <────── streaming
```

退避：`COM_ABSENT` 1s→5s 指数、`COM_BUSY` 定长 2s、`AGENT_DOWN` 1s→5s 指数、
`COM_BLOCKED` 不重试（等轮询消失）、`BAD_PARAMS` 不重试（要人改配置）。

## 五、红线

- 禁用优先级最高：配置 `enabled=true` 也压不过 `blocked.json`。
- 先落盘禁用再关 COM，反过来会有 1s 内被抢回的窗口。
- WSL 每次 open 前必须查 `ports`，不许凭本地缓存判断。
- 一个 COM 只有一个 handle，不抢占、不租约。
- PTY 侧校验位恒为 `N`，真实校验位固定在 Windows 侧配置。
- 拆除顺序：关数据 socket → 销毁 PTY → 删软链；close 幂等。
- 状态文件只追加字段，旧字段不删（工作台还在读）。

## 六、还没落的四块（交接清单）

| 文件 | 状态 | 说明 |
| --- | --- | --- |
| `scripts/serial_ctl.py` | 未写 | WSL 动态 supervisor：配置 watcher、reconcile、PTY、软链、状态文件 |
| `agent/serial_agent_win.py` | 未写 | 8766 宿主模块：handle 表、blocked 落盘、泵线程、端点路由 |
| `contract/contract.html` | 未写 | 8766 `/contract` 路由读它；内容同本页，先有本页可读 |
| `service/` | 不建 | 2026-12-01 决定：WSL 侧仍由 8766 用 `wsl.exe` 拉起，不建 systemd 单元 |
