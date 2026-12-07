# DONE.md — 完成日志（需求：0050 界面优化）

> 只追加，最新在上。记录做了什么、为什么、改了哪些文件（决策 #1）。

## 2026-12-07 09:22 ｜ 串口桥改由 8766 托管，台架恢复

**现象**：早上台架全线不通。`/run/hplc/serial/` 下四条软链全消失，工作台报
「could not open port /run/hplc/serial/simcon: No such file」。cco-创耀sdk 的
25 秒轮询循环在 09:13:38 起连续失败（先 Errno 5，后 503 路径不存在）。

**根因**：WSL 侧 supervisor 由**我的会话后台任务**拉起，会话切段时进程被回收，
桥和它建的 PTY、软链一起消失。桥本身没有故障；8766 侧也没有托住它。

```
正常：Windows 8766 ──services/bridge/start──→ WSL supervisor ──→ 四个口常驻
这次：我的后台任务 ──→ WSL supervisor ──会话结束即被回收──→ 全线消失
```

**处置**：
- 改走 8766 正式入口 `POST /api/v1/services/bridge/start`（mode=serial_ctl），
  supervisor pid 60006 父进程为 init，不再随会话消失。
- 补开 cco-main 工作台会话：重启期间 CCO 日志口无读者，日志断在 09:13。

**实测（重启后）**：
- `serial_ctl status`：cco-main / sta-main / simcon / simeter 四口全部 streaming。
- `verify_bridge`：enabled 4、channel_ok 4、workbench_ready 4，ready 全绿。
- `wb bench up`：四阶段全绿，10.5s；CCO 回帧正常，表收到查地址帧、能读到值。
- `case_run do 组网抄表`：三例全 PASS（台架自检 / 组网 / 抄表日常）。
- STA 入网：`nwk assoc ok [t1=50286]`，Backtrace 0 次。

**口径修正**：上一轮记录的「重启桥后 cco/sta 零出字」不再成立。直接读 cco-main
5 秒收到 116994 字节，CCO 一直在出字；之前看到 rx 冻结是**没有读者**，不是设备哑。

**补开 CCO 会话后复验**：cco-main rx 90786→96196（10 秒 +5410），
cco 会话日志 113335→117362（6 秒 +4027），读数与写盘都恢复。这一条闭环。

