#!/usr/bin/env python3
"""抄读挂测：30 分钟 × 6 次/分钟单抄（mode=single, 02H-F1, DI=00010000 电能）+ 每 30 次复位 STA。

判据（REQS-0053 / 交接书 §七）：
- 单次单抄能拿到表数据（645 应答含电能数据项）
- 连续 30 分钟共 180 次提交，成功率 ≥ 95%
- 每 5 分钟复位 STA 后 3 分钟内恢复抄读成功
- 提交失败 0；CCO 侧 no addr / addr not in devlist 计数不增长

输出：同目录 soak-YYYYMMDD-HHMM.jsonl（每次一行）+ 结束时 summary JSON。
用法：python3 soak_single.py [--minutes 30] [--interval 10]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime

WB = "http://127.0.0.1:8790"
TOK = open(os.path.expanduser("~/.cache/wb/ai_token")).read().strip()
METER = "123456789012"
ITEM = "00010000"          # 正向有功总电能
WB_PY = "/home/02-skill-fc/skills/shared/hardware-in-the-loop/wb-base/scripts/wb.py"
HERE = os.path.dirname(os.path.abspath(__file__))

ap = argparse.ArgumentParser()
ap.add_argument("--minutes", type=float, default=30.0)
ap.add_argument("--interval", type=float, default=10.0)
ap.add_argument("--reset-every", type=int, default=30)
ap.add_argument("--timeout", type=float, default=25.0)
args = ap.parse_args()

STAMP = time.strftime("%Y%m%d-%H%M")
JSONL = os.path.join(HERE, f"soak-{STAMP}.jsonl")
SUMMARY = os.path.join(HERE, f"soak-{STAMP}-summary.json")


def log(obj: dict) -> None:
    obj.setdefault("ts", datetime.now().isoformat(timespec="seconds"))
    with open(JSONL, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def req(path: str, payload=None, timeout: float = 40):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(
        WB + path, data=data, method="POST" if data else "GET",
        headers={"Authorization": "Bearer " + TOK, "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(r, timeout=timeout))


def parse_645_reply(hexs: str):
    """从 reply_hex 里切出内嵌 645 读数据应答，返回 (addr, DI, 数值, 原始 hex)。

    645-2007 应答：68 A0..A5 68 C(0x91) L data CS 16；data 每字节 +0x33。
    """
    digits = "".join(ch for ch in str(hexs) if ch in "0123456789abcdefABCDEF")
    b = bytes.fromhex(digits) if len(digits) % 2 == 0 else b""
    for i in range(len(b) - 14):
        if b[i] != 0x68 or b[i + 7] != 0x68:
            continue
        ln = b[i + 9]
        if i + 10 + ln + 2 > len(b):
            continue
        frame = b[i:i + 10 + ln + 2]
        if frame[-1] != 0x16:
            continue
        if sum(frame[:10 + ln]) % 256 != frame[-2]:
            continue
        ctrl = frame[8]
        data = bytes((x - 0x33) & 0xFF for x in frame[10:10 + ln])
        addr = "".join(f"{x:02X}" for x in frame[1:7])
        di = data[3::-1].hex() if len(data) >= 4 else ""
        val = ""
        if len(data) >= 8:
            raw = data[7:3:-1]          # 数值域低字节在前 → 还原成正序 BCD
            digits = "".join(f"{(x >> 4) & 0xF}{x & 0xF}" for x in raw)
            val = f"{int(digits) / 100.0:.2f}" if digits.isdigit() else ""
        return {"addr_wire": addr, "ctrl": f"{ctrl:02X}", "di": di,
                "value": val, "frame_hex": frame.hex().upper()}
    return None


def sta_reboot(idx: int) -> float:
    t0 = time.time()
    try:
        subprocess.run(["python3", WB_PY, "session", "send", "sta", "reboot",
                        "--wait-echo", "3"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=45)
        rec = {"kind": "sta_reboot", "read_index": idx,
               "sent_at": datetime.fromtimestamp(t0).isoformat(timespec="seconds")}
        log(rec)
        rows.append(rec)
    except Exception as e:  # noqa: BLE001
        log({"kind": "sta_reboot", "read_index": idx, "error": repr(e)})
    return t0


log({"kind": "start", "meter": METER, "item": ITEM, "minutes": args.minutes,
     "interval_s": args.interval, "reset_every": args.reset_every,
     "timeout_s": args.timeout})

deadline = time.time() + args.minutes * 60
n = 0
submit_fail = 0
reboot_marks: list = []   # [(read_index, t_reboot)]
rows = []
last_reboot_t0 = 0.0

while time.time() < deadline:
    n += 1
    tick = time.time()
    rec = {"kind": "read", "i": n, "submitted_at": datetime.now().isoformat(timespec="seconds")}
    try:
        snap = req("/api/simcon/batch_read",
                   {"meters": [METER], "max_concurrent": 1, "mode": "single",
                    "item": ITEM, "timeout": args.timeout})
        job_id = snap.get("job_id")
        rec["job_id"] = job_id
    except Exception as e:  # noqa: BLE001
        submit_fail += 1
        rec.update({"status": "submit_error", "error": repr(e)})
        log(rec)
        rows.append(rec)
        time.sleep(max(0.0, args.interval - (time.time() - tick)))
        continue

    # 单任务在飞：等它出结论（成功通常 0.4s；卡住最多 timeout）
    row = None
    hard = time.time() + args.timeout + 8
    while time.time() < hard:
        try:
            s = req(f"/api/simcon/batch_read/{job_id}")
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
            continue
        if s.get("finished") and s.get("rows"):
            row = s["rows"][0]
            break
        time.sleep(0.3)

    if row is None:
        rec.update({"status": "no_result", "note": "任务未在预算内结束"})
    else:
        rec.update({"status": row.get("status"), "elapsed_ms": row.get("elapsed_ms"),
                    "deny_code": row.get("deny_code"), "note": row.get("note")})
        parsed = parse_645_reply(row.get("reply_hex", "")) if row.get("status") == "success" else None
        if parsed:
            rec["reply_645"] = parsed
        rec["reply_tail"] = row.get("reply_hex", "")

    rec["ok"] = rec.get("status") == "success" and bool(rec.get("reply_645", {}).get("value"))
    if not rec["ok"] and rec.get("status") == "success":
        rec["fail_reason"] = "回帧无数据"
    elif not rec["ok"]:
        rec["fail_reason"] = {"nodata": "回帧无数据", "deny": "表侧拒绝"}.get(
            rec.get("status"), "无回帧")
    rec["since_reboot_s"] = round(time.time() - last_reboot_t0, 1) if last_reboot_t0 else None
    log(rec)
    rows.append(rec)

    if n % args.reset_every == 0 and time.time() < deadline:
        last_reboot_t0 = sta_reboot(n)

    time.sleep(max(0.0, args.interval - (time.time() - tick)))

reads = [r for r in rows if r["kind"] == "read"]
ok = [r for r in reads if r.get("ok")]
by_status: dict = {}
for r in reads:
    key = r.get("fail_reason") if not r.get("ok") else "success"
    by_status[key] = by_status.get(key, 0) + 1

# 复位后恢复时间：每次 reboot 到其后第一条成功
recovery = []
reboot_idx = [r["read_index"] for r in rows if r["kind"] == "sta_reboot" and "read_index" in r]
for ridx in reboot_idx:
    after = [r for r in reads if r["i"] > ridx]
    first_ok = next((r for r in after if r.get("ok")), None)
    if first_ok:
        t0 = next((x for x in rows if x.get("kind") == "sta_reboot" and x.get("read_index") == ridx), {})
        recovery.append({"after_read": ridx, "first_ok_read": first_ok["i"],
                         "gap_reads": first_ok["i"] - ridx,
                         "since_reboot_s": first_ok.get("since_reboot_s")})

summary = {
    "kind": "summary", "jsonl": JSONL,
    "started": reads[0]["submitted_at"] if reads else None,
    "finished": datetime.now().isoformat(timespec="seconds"),
    "submissions": len(reads), "submit_failures": submit_fail,
    "success": len(ok), "success_rate": round(len(ok) / len(reads), 4) if reads else 0.0,
    "by_outcome": by_status,
    "elapsed_ms_avg": round(sum(r.get("elapsed_ms", 0) for r in ok) / len(ok), 1) if ok else None,
    "elapsed_ms_max": max((r.get("elapsed_ms", 0) for r in ok), default=None),
    "sta_reboots": len(reboot_idx),
    "recovery_after_reboot": recovery,
    "last_energy_value": (ok[-1]["reply_645"]["value"] if ok else None),
}
with open(SUMMARY, "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)
log(summary)
