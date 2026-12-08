#!/usr/bin/env python3
"""把 soak jsonl 汇总成判据表（成功/失败分类、复位后恢复、节拍）。"""
import json, sys
from collections import Counter

path = sys.argv[1]
rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
reads = [r for r in rows if r.get("kind") == "read"]
ok = [r for r in reads if r.get("ok")]
reboots = [r for r in rows if r.get("kind") == "sta_reboot"]
outcomes = Counter((r.get("fail_reason") or "success") for r in reads)

recovery = []
for rb in reboots:
    idx = rb["read_index"]
    nxt = [r for r in reads if r["i"] > idx]
    first_ok = next((r for r in nxt if r.get("ok")), None)
    recovery.append({
        "after_read": idx,
        "reboot_sent": rb.get("sent_at"),
        "first_ok_read": first_ok["i"] if first_ok else None,
        "first_ok_latency_ms": first_ok.get("elapsed_ms") if first_ok else None,
        "since_reboot_s": first_ok.get("since_reboot_s") if first_ok else None,
        "failed_reads_between": sum(1 for r in nxt if r["i"] < (first_ok["i"] if first_ok else 10**9) and not r.get("ok")),
    })

summary = {
    "jsonl": path,
    "window": [reads[0]["submitted_at"], reads[-1]["submitted_at"]],
    "submissions": len(reads),
    "submit_failures": sum(1 for r in reads if r.get("status") == "submit_error"),
    "success": len(ok),
    "success_rate": round(len(ok) / len(reads), 4) if reads else 0,
    "by_outcome": dict(outcomes),
    "energy_values": dict(Counter(r.get("reply_645", {}).get("value") for r in ok)),
    "elapsed_ms_avg": round(sum(r.get("elapsed_ms", 0) for r in ok) / len(ok), 1) if ok else None,
    "elapsed_ms_max": max((r.get("elapsed_ms", 0) for r in ok), default=None),
    "sta_reboots": len(reboots),
    "recovery_after_reboot": recovery,
}
print(json.dumps(summary, ensure_ascii=False, indent=1))
dst = path.replace(".jsonl", "-summary.json")
open(dst, "w", encoding="utf-8").write(json.dumps(summary, ensure_ascii=False, indent=1))
print("->", dst)
