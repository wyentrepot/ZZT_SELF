# WSL 控制接口对接文档

Windows 侧常驻控制服务（`wsl-control.py`，计划任务 `FC-Wsl-Control` 拉起），把原
`wsl环境部署.bat` / `uart-map.ps1` 的全部开关封装为 HTTP 接口，供 WSL 侧前端直接调用。
Windows 侧不做页面，前端由 WSL 侧开发。

## 架构

```
WSL 前端  ──HTTP──▶  wsl-control.py (Windows, 0.0.0.0:8766, 计划任务常驻)
                          │ 转调
                          ▼
                     uart-map.ps1 -Action xxx -Json
                          │
              ┌───────────┼─────────────┐
              ▼           ▼             ▼
        usbipd/串口桥   解析网关8700   诊断服务8765
```

## 基地址：如何取 Windows 宿主机 IP（WSL 内执行）

```bash
# NAT 模式（默认）：取默认网关 IP
ip route show default | awk '{print $3}'
# 或
grep nameserver /etc/resolv.conf | awk '{print $2}'
```

- **`localhost:8766` 在 NAT 模式下不通**，必须用上面取到的宿主 IP。
- WSL 镜像网络（`networkingMode=mirrored`）模式下可用 `localhost`。
- 控制服务本身：`http://<宿主IP>:8766`；解析网关 `8700`、诊断服务 `8765` 前端也可直连。

## 接口一览

### GET /health

服务存活探针。响应：`{"status":"ok","service":"wsl-control","pid":1234,"ps1_exists":true}`

### GET /api/status（前端主数据源）

聚合四块状态的 JSON，即 `uart-map.ps1 -Action status -Json` 的 `data` 原样透出：

```jsonc
{
  "ok": true, "action": "status", "error": null,
  "data": {
    "usbipd": {
      "available": true,                       // usbipd.exe 是否安装
      "devices": [                              // USB 串口设备（usbipd 视图）
        {"busid": "4-1", "vidpid": "10c4:ea60", "name": "...(COM4)", "state": "Shared|Attached|Not shared"}
      ]
    },
    "bridge": {                                 // Python 串口桥
      "windows": {"running": false, "pid": null},   // Windows 桥进程（false = COM 已释放给 Windows）
      "wsl": {                                  // WSL 侧 supervisor
        "running": true, "pid": 34898, "error": null,
        "ports": [                              // 每个映射口
          {"id":"listener","windows_com":"COM27","client_connected":true,
           "control_connected":true,"desired_baud":115200,"link":"/run/hplc/serial/listener","enabled":true}
        ]
      }
    },
    "gateway": {                                // 解析网关 8700
      "port": 8700, "running": false, "pid": null,
      "health": {"status":"ok","dll_available":true},   // running 时才有
      "health_error": null
    },
    "diag": {                                   // 诊断服务 8765
      "task": "FC-Diag-Service", "task_installed": true, "task_state": "Running|Stopped|null",
      "instances": [{"pid":111,"name":"python.exe"}],
      "health_ok": true,
      "health": {"service":"fc-service-8765","version":"0.3.1"},
      "state": {"port":"COM8","port_open":true,"logged_in":true,"mode":"auto",
                "start_running":false,"error":null},
      "warnings": []
    }
  }
}
```

> `/api/status` 每次 会临时拉起 powershell 探测（约 2~8 秒），轮询间隔建议 ≥10s；
> 变更动作的响应里已带对应 block 的最新状态，一般无需额外轮询。

### 变更动作（POST，响应同样为 `{ok, action, error, data:<对应block>}`）

| 方法 | 路径 | 作用 | 典型耗时 |
|---|---|---|---|
| POST | `/api/usbipd/map` | 映射所有 Shared 串口到 WSL（usbipd attach + 加载驱动） | 5~30s |
| POST | `/api/usbipd/restore` | 释放所有 Attached 串口回 Windows | 3~10s |
| POST | `/api/bridge/start` | 启动 Python 串口桥（WSL supervisor + Windows 桥） | 3~15s |
| POST | `/api/bridge/stop` | 停止 Windows 桥，**COM 释放给 Windows 工具**（WSL supervisor 保留） | 2~5s |
| POST | `/api/bridge/toggle` | 桥在跑则停、没跑则起 | 3~15s |
| POST | `/api/gateway/start` | 启动解析网关（8700） | 3~20s |
| POST | `/api/gateway/stop` | 停止解析网关 | 1~3s |
| POST | `/api/diag/start` | 启动诊断服务（8765） | 2~30s |
| POST | `/api/diag/stop` | 停止诊断服务 | 2~5s |
| POST | `/api/diag/restart` | 重启诊断服务 | 5~35s |
| POST | `/api/v1/services/diag/com` | **更换诊断服务串口**：改 FC-Diag-Service 任务 `/TR` 注入 `--com` 并重启 | 5~40s |

- 成功与否看 `ok` 字段：`ok:false` 时 `error` 有中文错误描述（HTTP 仍为 200）。
- `services/diag/com` 请求体 `{"com":"COM11"}`；目标口必须在系统串口列表里且未被已接管的桥映射占用；
  返回 `{changed, com, previous, task, stale_mappings, status}`，`stale_mappings` 是仍记录旧口的禁用桥映射。
- `usbipd/map` 仅对 `state == "Shared"` 的设备生效；设备是 `Not shared` 时需先
  （管理员 Windows 侧）`usbipd bind`，或改用 Python 串口桥（推荐，无需共享）。

### 查询类（GET，轻量）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/bridge/status` | 只查串口桥（比 /api/status 快） |
| GET | `/api/diag/status` | 只查诊断服务 |
| GET | `/api/bridge/log?lines=100` | tail `%USERPROFILE%\.serial-bridge\bridge.log` |
| GET | `/api/gateway/log?which=out\|err&lines=100` | tail 解析网关日志 `parse_svc.out/err.log` |

### HTTP 状态码约定

| 码 | 含义 |
|---|---|
| 200 | 正常返回（业务失败也走 200，看 `ok`/`error`） |
| 405 | 变更动作用了 GET |
| 404 | 路径不存在 / 日志文件不存在 |
| 503 | busy：另一个控制动作执行中（全局互斥），稍后重试 |
| 502 | uart-map.ps1 输出异常（带 `stdout_tail`/`stderr_tail` 便于排查） |
| 504 | powershell 执行超时 |

所有响应带 `Access-Control-Allow-Origin: *`（前端页面跨源可直接调）。

## curl 示例（WSL 内）

```bash
HOST=$(ip route show default | awk '{print $3}')

# 全量状态
curl -s http://$HOST:8766/api/status | jq

# 串口桥开关
curl -s -X POST http://$HOST:8766/api/bridge/toggle | jq '.data.bridge'

# 释放串口回 Windows（走 usbipd）
curl -s -X POST http://$HOST:8766/api/usbipd/restore

# 桥日志
curl -s "http://$HOST:8766/api/bridge/log?lines=50" | jq -r '.lines[]'
```

前端 fetch 注意：变更动作请设置足够超时（30~90s），busy(503) 做重试或提示。

## 服务管理（Windows 侧，管理员）

```powershell
schtasks /Run   /TN FC-Wsl-Control    # 启动
schtasks /End   /TN FC-Wsl-Control    # 停止
schtasks /Query /TN FC-Wsl-Control    # 查询
```

- 日志：`%USERPROFILE%\.wsl-control\service.log`（2MB x 3 滚动）
- 登录自启、失败 1 分钟自动重启；改完 `wsl-control.py` 后 `/End` 再 `/Run` 即生效
- 原 `wsl环境部署.bat` 交互菜单 / `uart-map.ps1 -Action xxx` 手动用法**全部保留**，
  与接口操作的是同一套逻辑、同一份状态
