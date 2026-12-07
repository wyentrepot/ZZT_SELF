# REQS.md — 需求基线（需求 ID：0051，标题：simcon 会话句柄自愈）

> 本文件遵循「需求只追加、不覆盖」ADR 模式（决策 #1）。
> **顶部「当前生效基线」只存最新版本**；所有历史变更追加在下方「变更记录」，禁止静默覆盖。

---

## 当前生效基线（版本：v1，更新：2026-12-07）

### 目标
串口桥被别处重建端口（烧录、ensure 会话、桥重启）后，simcon/simeter 这类
**已打开的会话**能自己跟上新的 pts，不需要人工 `close` / `enable`；
软链短暂消失后能自己重建，调用方不需要知道。

### 需求点
- 会话句柄还活着但**指向已失效的旧 pts** 时，能自愈（现状：静默假死，只有人工干预）。
- 连续 `open → 写 → close` 若干次不出现 `[Errno 5] Input/output error`。
- `/run/hplc/serial/<id>` 软链短暂消失后能重建，调用方无感。

### 验收标准
- [ ] 别处重建口后，simcon 会话自愈，无需人工 close/enable
- [ ] 连续 open→写→close 200 次零 EIO
- [ ] 软链短暂消失后自动重建

### 关联代码分支（仅记录）
master

---

## 变更记录（只追加，禁止覆盖）

### 变更 1 ｜ 2026-12-07 ｜ 工作台负责人
- **改成什么**: 初始版本
- **为什么**: cco-创耀sdk 报 simcon 口 2026-12-07 上午再次失效，两类症状与上次 relay 线程死不同形态
- **影响**: 待定
- **变更前基线**: 无
- **变更后基线**: v1
- **被取代**: 无（初始版本）

---

## 原始故障记录（cco-创耀sdk 提供，原文保留）

### 时间线（2026-12-07）
- 09:03–09:07 烧 CCO 固件（cco-main，COM12），期间桥重建过、pts 变号。
- 09:07:2x AI 用例「组网抄表」判 `bench.simcon_online=no`，原始报错：

```
simcon 通道假死：句柄指向旧设备（打开时 /dev/pts/4，现在软链指向 /dev/pts/631）：
端口被重建过，需要重建通道 —— 请重建该口（关掉再打开 simcon）后重试
```

  整轮用例因此 blocked（不是产品问题，但挡测试）。
- 09:08 `wb simcon close` 释放，重新打开后恢复正常。
- 09:09:21–09:13:11 正常跑 9 轮（02 F1 + 645 payload 点抄，每轮都抄通）。
- 09:13:38 第 10 轮：`发送失败: SerialException('write failed: [Errno 5] Input/output error')`
- 09:14:03 第 11 轮：同样 EIO。
- 09:14:29 第 12 轮：HTTP 503 `模拟集中器单步执行失败：[Errno 2] could not open port /run/hplc/serial/simcon: [Errno 2] No such file or directory`（软链当时直接不见了）。
- 09:15 桥重建后软链恢复（现为 /dev/pts/4），cco-main→/dev/pts/2、simeter→/dev/pts/3、sta-main→/dev/pts/0。

### 两类症状（与上次 relay 线程死不是同一形态）
1. 会话句柄指向已失效的旧 pts（打开时 `/dev/pts/4`，软链已指到 `/dev/pts/631`），会话状态看起来正常，实际写不进去。
2. 写入连续 EIO 后，`/run/hplc/serial/simcon` 软链消失，重新 open 报 ENOENT。

### 对方线索
- 每次「别处重建口」（烧录、ensure 会话、桥重启）都会让 pts 变号；持有旧句柄的 simcon/simeter 会话不会自己跟上，于是静默假死。
- 上次的 `_relay_dead` + 每秒 reconcile 只覆盖「转发线程已退出但状态还是 streaming」，覆盖不到「句柄还活着但指向旧设备」和「软链消失」这两种。
