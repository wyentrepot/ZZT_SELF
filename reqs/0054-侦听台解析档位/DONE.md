# DONE — 0054 侦听台解析档位运行期可恢复

## 一句话
解析档位从「启动定死」改成「运行期按 TTL 重探 + 失败置脏」，网关后起/掉线恢复都不用重启 8790；
CLI 直接报档位、原因和恢复方法；已有索引能就地补解析（27216 帧 116 秒补完，0 失败）。

## 正常链路 vs 这次断在哪

```
正常：建索引 → 每帧问解析网关（/api/parse）→ 拿到 FrmType/NID/Detail → 写进索引
      查帧/追踪 → 读这些物化列 → 判中央信标、断链定位

这次：工作台 18:00 先起，解析网关 次日 16:45 才起
  ① 启动探测一次：local DLL 没有 → remote 探 /api/version 失败 → parse_backend=none
     └ 之后再也不探（没有 TTL、失败不回退重试）
  ② 索引照建，但深度解析整段跳过：27216 帧 summary_json 全空、frm_type 全 None
     └ parse_error 也是空的——因为压根没去调解析，不是调了失败
  ③ 网关起来后：进程还是 none 档，索引里还是 None，只能重启进程或去翻 sqlite
     └ CLI 也不报档位，看不出「是档位问题」还是「帧本身没这个字段」
```

## 修了什么（四处）

1. **运行期重探测**（新增解析后端门面）：local → remote → none 三档按 TTL 复查；
   none 档用更短的复查周期（10s，探测只有一个 GET），remote 档 45s 复核一次；
   **解析调用一旦失败立刻置脏**，下一次调用就重新判定，不用等 TTL。
2. **状态可读**：档位状态带原因码（`not_configured` / `unreachable` / `dll_unavailable` /
   `bad_response`）+ 明细 + 恢复方法，`/api/version`、`/api/logs/status`、`/api/logs/open`、
   帧查询响应都带；`/api/parse` 在 none 档回 503 时把原因和恢复方法写进 detail。
3. **索引补解析**：新增 `POST /api/logs/reparse`，用当前后端补当前索引里深度字段为空的帧
   （**只补空、不覆盖已有结果**，幂等）；历史 `idx-*` 保持只读口径，返回 409 并提示对源日志重新建索引。
4. **CLI 暴露**：`wb listener index` / `frames` 打印档位、原因、恢复方法、深度覆盖度与提示；
   新增 `wb listener reparse` 一条命令补解析。

## 验证（三条判据，全部实测）

### 判据 1：网关在线、不重启工作台，重新建索引有 frm_type
`wb listener index /home/H_CCO/002/reqs/0027-网络崩溃/侦听台日志.txt`
- 27216 帧 / 0 解析错误 / 耗时 145s，新建 `idx-20261209-170238-0351ab8d`
- 输出「解析档位=remote（http://172.25.0.1:8700）深度解析可用」
- 帧类型分布（全量 GROUP BY）：终端主动并发抄表 10794、ACK 6280、发现列表 3220、
  网间协调 1742、发现信标 1123、代理信标 838、关联确认 683、**中央信标 674**、事件上报 506 …

### 判据 2：网关离线时 CLI 明确报 none 与原因
把 `config/remote_parse.json` 指到关闭端口后重启进程（模拟「网关还没起」）：
```
解析档位=none（深度解析不可用，帧仍入库可查）
原因=unreachable: ConnectError: [Errno 111] Connection refused
恢复: 在 Windows 侧启动解析网关（…）；网关起来后工作台会在重探测周期内自动接上，不需要重启工作台进程
深度覆盖: 已解析 0/27216 帧，缺 27216 帧，解析错误 0 帧
⚠️ 该索引有 27216 帧深度字段为空：当前解析后端=none（原因=unreachable），先把网关恢复；恢复后 wb listener reparse 补解析，无需重启工作台
```

### 判据 3：恢复网关后无需重启进程即可重新解析
改回真实网关地址后 **不重启进程**：
- 12 秒后同一条命令变成「解析档位=remote（http://172.25.0.1:8700）深度解析可用」；
- 提示随之变成「wb listener reparse 就地补解析」；
- `wb listener reparse` 补完 27216 帧：成功 27016 + 先前试跑 200 = 全部，失败 0，耗时 116s，
  帧类型立刻有值（中央信标 674、ACK 6280 …），深度覆盖 27216/27216。

### 回归
- `apps/listener/test_parser_backend.py`（新增 9 条）：TTL 重探、失败置脏、none 档原因与恢复方法、
  补解析只补空/幂等、历史索引拒绝、帧查询带档位与提示 —— 9 passed
- `apps/listener` 全量：与改动前同一批失败集合（16 failed + 2 errors，全部为环境/他人未提交改动：
  Mono 不可用、本地 DLL 构建产物、`/api/logs/frames` 的 `fields` 入参与 FakeLogService 不一致、
  tkinter/UI 快照），本次改动未新增失败
- `apps/workbench/test_ai_api.py / test_ai_operations.py / test_ai_trace.py / test_ai_v2_api.py`：103 passed

## 改动文件
- `apps/listener/parser_backend.py`（新增）：解析后端门面（TTL 重探、失败置脏、状态可读）
- `libs/shared/remote_parser.py`：新增 `probe_remote_parse()`（不抛异常、给原因码）与恢复方法文案
- `apps/listener/app.py`：启动改为构造门面；`/api/version`、`/api/logs/status`、`/api/logs/open` 带档位；
  `/api/parse` 的 none 档 503 带原因；新增 `POST /api/logs/reparse`
- `apps/listener/log_service.py`：深度解析口径收成一处（建索引/串口追加/补解析共用）；
  none 档不逐帧试解析；状态与帧查询带档位、深度覆盖度、补解析提示；新增 `reparse_current()`
- `apps/listener/test_parser_backend.py`（新增 9 条）
- CLI（在技能仓 `shared/hardware-in-the-loop/wb-base/scripts/wb.py`，**未提交**，见下）：
  `listener index/frames` 打印档位与提示，新增 `listener reparse`

## 未做 / 要留意的
- CLI 改动在技能仓库（`/home/02-skill-fc/skills`）工作区，**没有提交**——该仓库不是本工作区，
  按授权边界只改不提交；要让所有人拿到，需要在那边单独提交一次。
- 历史 `idx-*` 索引不就地改写（沿用「索引库只读」红线）；补解析只针对当前索引，
  历史索引走重新建索引。
- 工作台进程重启仍会带走串口会话（CCO/STA 日志会话需 ensure 回来），这是既有限制，本次未动。
