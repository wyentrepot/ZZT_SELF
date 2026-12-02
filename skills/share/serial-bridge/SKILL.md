---
name: serial-bridge
description: 串口接管与串口桥的唯一入口——要把 Windows 的某个 COM 接到 WSL 用（「COM9 接过来」「这个口 115200」「改个波特率」「把口还回去」「看现在接了什么」），或要改桥本身、重装部署、排「路径消失/通道连不上/端口冲突」，都读我。拿到 /run/hplc/serial/<id> 之后怎么读写，是调用方的事：帧解析走 wb-appframe，烧录走 wb-flash，模拟设备走 wb-simeter/wb-simcon。
argument-hint: "[COM9 | 改波特率到 19200 | 把 COM9 还回去 | 看现在接了什么 | 桥自检]"
metadata:
  author: reasonix
  version: "3.0.0"
  applies-to: /01-workfile-ai/01-zzt/ZZT_SELF
---

# 串口桥（serial-bridge）

一个技能管完串口这一域：**怎么接管、桥怎么工作、坏了怎么修、部署在哪**。
2026-12-01 起本目录是唯一真相源——脚本、测试都在这里，不再散在 `tools/serial_bridge/`。

```text
Windows COMx ──pyserial──► TCP ──► PTY ──► /run/hplc/serial/<id>
```

## 0. 本技能自带的目录

| 目录 | 内容 | 用途 |
| --- | --- | --- |
| `scripts/` | `serial_cli.py` | 操作 CLI：`status` / `use` / `baud` / `free` / `doctor`，直连 8766 |
| `scripts/` | `serial_bridge.py` | 单文件双端泵：`windows` 端持 COM，`wsl` 端建 PTY 与软链 |
| `scripts/` | `verify_bridge.py` | 通道验证客户端，`ok=true` 时退出码 0 |
| `tests/` | `test_serial.py` / `test_serial_bridge.py` | 纯 WSL 可跑，不依赖 Windows |
| `contract/` | `contract.json`（机器真相）、`README.md`（人读摘要）、`check_contract.py` | 串口代理 v1 契约：端点/错误码/状态机/权限矩阵，改契约先改 json 再跑校验 |
| `tests/` | `test_contract.py` | 校验器自身的用例，证明坏契约会被拒 |

> 目录里**不许再有叫 `serial.py` 的文件**：Windows 用 `pythonw 脚本` 跑 `serial_bridge.py` 时
> 脚本目录排在 `sys.path` 最前，`import serial` 会解析到同目录同名文件，pyserial 拿不到，
> 报 `module 'serial' has no attribute 'Serial'`（2026-12-01 实际踩过）。

## 1. 命令

```bash
S=skills/share/serial-bridge/scripts/serial_cli.py
python3 $S status            # 看现在接了什么
python3 $S use COM9          # 接管，拿 /run/hplc/serial/COM9
python3 $S baud COM9 19200   # 只改速率
python3 $S free COM9         # 交还给 Windows 工具
python3 $S doctor            # 桥/通道/占用自检
```

`id` 缺省取 COM 名（`COM9` → `/run/hplc/serial/COM9`），要别的名字用 `--id`。
接管不给参数就是 **115200 / 8N1**，立即生效；用户说了速率以用户为准。

## 2. 代价：什么操作会打断别的口

| 操作 | 影响 |
| --- | --- |
| `use`（新增口） | **重启 Windows 桥，所有口断连 5~15 秒**，然后回来 |
| `use`（口已在手） | 什么都不做，只报路径；带不同 `--rate` 时退化成热改 |
| `baud` | 只动这一个口，**不重启**，路径不变（PTY termios → 控制口 → Windows 重开 COM） |
| `free` | 改配置 + 重启桥，该口路径消失，COM 回到 Windows 工具手里 |

报结果给用户时把这条带上：新增口会断一下其它口，改速率不会。

## 3. 输出判读

`status` 六列：`ID / COM / PATH / RATE / FRAME / OWNER / CH`。

- `OWNER`：`serial-bridge`（桥占着）/ `free`（系统有这个 COM 但没人持）/ `absent`（没插或被别的驱动占了）/ `disabled`（已交还）/ `fc-diag`（诊断服务占着）。
- `CH`：`ok` 表示 Windows 数据通道已连上；`-` 说明桥没连这个口。
- `absent` 最常见：先查接线和驱动，不要反复 `use`。

`use` 回 `✅ 已接管 COM9 → /run/hplc/serial/COM9` 就算成了，把路径交出去即可。
`baud` 成功回 `applied=termios`（应用开着这条 PTY）；应用没打开 PTY 时退到控制口下发；两条都不通会明确报「没生效」。

## 4. 三条固定约束

- **PTY 侧恒为 `N`**。真实校验位（E/O）固定在 Windows 侧 `config/serial_bridge.json` 的 `parity`。在 WSL 用 `parity="E"` 打开 PTY 直接 `Invalid argument`。
- **波特率动态**：应用改 `ser.baudrate` → WSL supervisor 轮询 termios → 经控制口通知 Windows 持锁重开 COM。切换瞬间几十毫秒中断，协议侧要能重试。
- **无 DTR/RTS/流控**，需要硬件复位的场景不适用。

同一物理口同一时刻只有一个持有者：桥 / 诊断服务 8765 / 厂商工具 / 直连脚本互斥，不做抢占与租约。

## 5. 部署（装一次就不再动）

Windows 侧**不留副本**：8766 直接用 `\\wsl.localhost\Ubuntu-22.04\` 走 UNC 跑仓库里的
`skills/share/serial-bridge/scripts/serial_bridge.py`，路径取自设置 `bridge.script_rel`。
所以改桥只改仓库，不用往 Windows 复制脚本。

- 8766 宿主：`D:\13-fc_tool\01-win服务器-通道管理\wsl-control.py`（计划任务 `FC-Wsl-Control` 登录启动），设置与令牌在 `C:\Users\%USERNAME%\.wsl-control\`。
- WSL 侧 supervisor（2026-12-01 起）：`serial_ctl.py start --config config/serial_bridge.json`，
  由 8766 的 `services/bridge/start` 拉起；单实例靠 `flock(/run/hplc/serial/serial_ctl.lock)`，
  重复调 start 直接退出 0。回滚到老双端桥用 `serial_bridge.py wsl start`（8766 设置
  `bridge.supervisor=serial_bridge` 即可切回）。
- Windows Python 需装 pyserial；版本 3.13 + pyserial 3.5 已在本机验证。
- 往 Windows 盘写文件：本机实测（2026-12-01）`.py/.json/.ps1/.html/.bat/.md` 六种扩展名写入 D: 与 C: 后 Windows 侧 md5 与 WSL 一致、无加密乱码；**部署脚本仍要写完回读 md5，不一致就停下报错**。

诊断（Windows 桥**未运行**时最准）：

```bat
python.exe <脚本> windows --config <json> --check
```

`tcp_reachable=false` 是 WSL 侧没起；`com_openable=false` 是 COM 被别的进程占着。

## 6. 故障对照

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| 路径不存在（`No such file`） | WSL supervisor 没起，或该口 `enabled=false` | `status` 看 OWNER；`use` 重新接管 |
| `Invalid argument` 打开就失败 | 用了 `parity="E"` | 改回 `N` |
| 通道 `client_connected=false` | Windows 桥没起 / TCP 不通 | `doctor`；8766 `services/bridge/start` |
| `config_stale=true` | 配置刚写入、桥还没轮到下一轮热加载（<1s），或旧版桥不报载入时刻 | 先等 1–2 秒重查；仍报过期才重启两侧桥，**不要 SIGHUP** |
| 两个域抢同一 COM（`conflict`） | 桥与诊断服务 8765 同口 | 8766 `ports/<id>/disable` 让口，别硬抢 |
| 路径在但收不到数据 | 波特率与设备落点不一致 | `baud <COM> <rate>` 对齐业务速率 |

## 7. 红线与已废弃

- **一个口一个持有者**：`OWNER=fc-diag` 时不要抢。
- **不自己改配置文件**：接管只走 `serial use`，`config/serial_bridge.json` 是桥的真相源。工作台按 mapping_id 打开串口需要 `config/serial_ports.json` 有同名条目，这一步目前没自动化。
- **不要 usbipd**：`/api/usbipd/*` 返回 410，不 attach/detach，不枚举 `/dev/ttyACM*`。
- **PTY 侧不写 `parity="E"`**。
- **不在文档里抄 COM↔mapping 对照表**：真相源是配置，实时值读 `/api/v1/ports`。

## 8. 相关文件

| 文件 | 用途 |
| --- | --- |
| `config/serial_bridge.json` | 桥配置真相源：COM、TCP/控制口、物理参数、`link_dir` |
| `config/serial_ports.json` | 工作台 mapping：id ↔ `/run/hplc/serial/<id>` |
| `tools/win_host/wsl-control.py` | 宿主控制面 8766：`/api/v1/ports`、`ports/{id}/baud`、doctor、`bridge.script_rel` |
| `apps/workbench/serial_bridge_api.py` | 工作台 `/api/serial-bridge/status\|verify` |
